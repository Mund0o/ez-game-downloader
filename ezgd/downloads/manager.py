"""Download queue: scheduling, persistence, recovery and user commands.

Runs entirely on the core asyncio loop. Every state change is written to
SQLite so the queue survives crashes and restarts: interrupted transfers come
back as *queued* and resume (HTTP via Range, torrents via resume data).
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ezgd.core.fsutil import InsufficientSpaceError, ensure_free_space, format_bytes, is_within, safe_filename
from ezgd.database.repositories import DownloadRepository
from ezgd.downloads import activity as act, queue_order
from ezgd.downloads.http_engine import DownloadError, HttpEngine
from ezgd.downloads.models import DownloadKind, DownloadStatus, DownloadTask, TorrentFile
from ezgd.downloads.torrent_engine import TorrentEngine, TorrentError, inspect_torrent, magnet_info_hash
from ezgd.net.client import SafeHttpClient
from ezgd.net.urls import UnsafeURLError, validate_url

log = logging.getLogger(__name__)

Emit = Callable[[str, Any], None]
ACTIVE = {DownloadStatus.METADATA, DownloadStatus.CHECKING, DownloadStatus.DOWNLOADING, DownloadStatus.VERIFYING}


class DownloadCommandError(Exception):
    pass


class DuplicateDownloadError(DownloadCommandError):
    pass


class DownloadSlots:
    """The one "downloads at once" limit, shared by the queue here (core thread) and the in-app browser's downloads
    (interface thread). The browser's used to start without asking: eight parts clicked on a file host's page ran at
    once with the limit at 1. Both sides count and start under ``lock``. The browser's waiting downloads go first: their
    links are open already and expire."""

    def __init__(self, limit: Callable[[], int]):
        self.lock = threading.Lock()
        self.limit = limit
        self.queue_running = 0
        self.browser_running = 0
        self.browser_waiting = 0
        self.browser_files: tuple[tuple[str | None, str], ...] = ()     # (game id, file name) not finished yet


class DownloadManager:
    def __init__(self, repo: DownloadRepository, settings, http: HttpEngine, torrents: TorrentEngine | None,
                 emit: Emit, *, client: SafeHttpClient | None = None,
                 on_completed: Callable[[DownloadTask, Path | None], Any] | None = None,
                 log_event: Callable[[str, str, str, str | None], None] | None = None):
        self.repo = repo
        self.settings = settings
        self.http = http
        self.torrents = torrents
        self.emit = emit
        self.client = client
        self.on_completed = on_completed
        self.log_event = log_event or (lambda *a: None)
        self.finishing: set[int] = set()          # downloaded, now being put into the Library
        self.tasks: dict[int, DownloadTask] = {}
        self._jobs: dict[int, asyncio.Task] = {}
        self._post_jobs: set[asyncio.Task] = set()
        self._wake = asyncio.Event()
        self._loop_task: asyncio.Task | None = None
        self._stopping = False
        self._last_emit: dict[int, float] = {}
        self._last_persist: dict[int, float] = {}
        self._last_resume_save = time.monotonic()
        self.is_playing: Callable[[], bool] = lambda: False     # set by the core: a game is running
        self._playing = False
        self.slots = DownloadSlots(lambda: self.max_concurrent)
        self._limit_changed = False
        self.on_gone: Callable[[DownloadTask], Any] | None = None    # a download was cancelled, or removed unfinished
        self._held: set[int] = set()              # downloads put back in the queue outside the download hours
        self._start_now = False                   # "Start now": these hours do not count until they come round again
        self._bytes_before: dict[int, int] = {}   # (for each download's own average)

    # ------------------------------------------------------------ lifecycle
    @property
    def max_concurrent(self) -> int:
        return int(self.settings.settings.max_concurrent_downloads)

    async def start(self) -> None:
        for task in self.repo.all():
            self.tasks[task.id] = task
            self._recover(task)
        self._loop_task = asyncio.create_task(self._run(), name="download-scheduler")

    def _recover(self, task: DownloadTask) -> None:
        changed = False
        if task.status in ACTIVE:
            task.status = DownloadStatus.QUEUED
            task.status_detail = "Resuming after restart"
            changed = True
        if task.kind is DownloadKind.HTTP and not task.status.is_finished:
            part = self.http.part_path(task)
            try:
                size = self.http.partial_size(part)
            except DownloadError as exc:
                if task.status is DownloadStatus.PAUSED:
                    log.warning("paused download %s: %s", task.id, exc)
                else:
                    self._fail(task, str(exc))
                return
            if size != task.downloaded_bytes:
                task.downloaded_bytes = size
                changed = True
        if task.kind is DownloadKind.TORRENT and task.torrent_file and Path(task.torrent_file).exists():
            try:
                meta = inspect_torrent(Path(task.torrent_file).read_bytes())
                task.files = meta.files
                for f in task.files:
                    if task.selected_files is not None and f.index not in task.selected_files:
                        f.priority = 0
            except Exception as exc:
                log.warning("stored torrent for task %s is unreadable: %s", task.id, exc)
        if task.kind is DownloadKind.TORRENT and task.status is DownloadStatus.PAUSED and self.torrents:
            try:
                self.torrents.add(task, paused=True)
            except TorrentError as exc:
                log.warning("could not reload paused torrent %s: %s", task.id, exc)
        if changed:
            self.repo.update(task)

    async def shutdown(self) -> None:
        self._stopping = True
        if self._loop_task:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
        for tid, job in list(self._jobs.items()):
            job.cancel()
        if self._jobs:
            await asyncio.gather(*self._jobs.values(), return_exceptions=True)
        if self.torrents:
            await asyncio.to_thread(self.torrents.save_all_resume_data)
        self.activity.save()
        for task in self.tasks.values():
            self.repo.update(task)
        if self.torrents:
            await asyncio.to_thread(self.torrents.shutdown)

    # ------------------------------------------------------------ scheduler
    # ------------------------------------------------------------ download hours / playing
    def outside_hours(self, now: time.struct_time | None = None) -> bool:
        """Download hours are on and it is not one of them now (a span may go past midnight: 22:00–07:00)."""
        s = self.settings.settings
        if not getattr(s, "download_hours", False):
            return False
        t = now or time.localtime()
        cur = t.tm_hour * 60 + t.tm_min
        a = int(s.download_from[:2]) * 60 + int(s.download_from[3:])
        b = int(s.download_to[:2]) * 60 + int(s.download_to[3:])
        if a == b:
            return False                          # the whole day
        inside = a <= cur < b if a < b else (cur >= a or cur < b)
        return not inside

    def waits_for_hours(self) -> bool:
        """Outside the download hours, and the user has not said "Start now"."""
        if not self.outside_hours():
            self._start_now = False                # (used up: the next time they wait again)
            return False
        return not self._start_now

    async def start_now(self) -> None:
        """Download now although it is outside the download hours, until they start by themselves."""
        self._start_now = True
        for t in self.tasks.values():
            if t.status is DownloadStatus.QUEUED and t.status_detail == self._hours_text():
                t.status_detail = None
                self._publish(t, force=True)
        self._held.clear()
        self.wake()

    def _hours_text(self) -> str:
        s = self.settings.settings
        return f"Waits for the download hours ({s.download_from}–{s.download_to})"

    def _apply_hours(self) -> None:
        if not self.waits_for_hours():
            if self._held:
                self._held.clear()
                for t in self.tasks.values():
                    if t.status is DownloadStatus.QUEUED and t.status_detail == self._hours_text():
                        t.status_detail = "Download hours started"
                        self._publish(t, force=True)
            return
        for task in [t for t in self.tasks.values() if t.status in ACTIVE]:
            self._hold(task)

    def _hold(self, task: DownloadTask) -> None:
        """Back into the queue until the download hours start (resumed by itself then — not a user pause)."""
        self._requeue(task, self._hours_text())
        self._held.add(task.id)
        log.info("download %s waits for the download hours", task.id)

    def _requeue(self, task: DownloadTask, why: str) -> None:
        if task.kind is DownloadKind.HTTP:
            job = self._jobs.get(task.id)         # (it leaves _jobs when it has ended: not started again before that)
            if job:
                job.cancel()
        elif self.torrents and task.id in self.torrents.handles:
            self.torrents.pause(task)
        task.status = DownloadStatus.QUEUED
        task.status_detail = why
        task.speed = 0.0
        self._persist(task, force=True)
        self._publish(task, force=True)

    def _apply_rates(self) -> None:
        """The speed limits in effect: the user's, and the lower "while playing" one while a game runs."""
        s = self.settings.settings
        play = int(getattr(s, "play_speed_limit_kbps", 0) or 0) if self._playing else 0

        def eff(limit: int) -> int:
            limits = [x for x in (int(limit or 0), play) if x > 0]
            return min(limits) if limits else 0
        self.http.bucket.set_rate(eff(s.http_speed_limit_kbps) * 1024)
        if self.torrents:
            self.torrents.apply_settings({
                "listen_port": s.torrent_listen_port, "max_connections": s.torrent_max_connections,
                "download_limit_kbps": eff(s.torrent_download_limit_kbps),
                "upload_limit_kbps": s.torrent_upload_limit_kbps, "enable_dht": s.torrent_enable_dht,
                "enable_lsd": s.torrent_enable_lsd, "enable_upnp": s.torrent_enable_upnp,
                "stall_minutes": s.torrent_stall_minutes})

    def _check_playing(self) -> None:
        try:
            playing = bool(self.is_playing())
        except Exception:
            playing = False
        if playing != self._playing:
            self._playing = playing
            if int(getattr(self.settings.settings, "play_speed_limit_kbps", 0) or 0):
                log.info("a game %s: download speed %s", "started" if playing else "ended",
                         "limited while playing" if playing else "back to normal")
                self._apply_rates()

    async def _run(self) -> None:
        while not self._stopping:
            try:
                self._check_playing()
                self._apply_hours()
                self._schedule()
                if self.torrents:
                    self._poll_torrents()
                self._measure()
            except Exception:
                log.exception("download scheduler error")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), 1.0)
            except asyncio.TimeoutError:
                pass

    @property
    def activity(self) -> act.Activity:
        return self.http.activity

    def _measure(self) -> None:
        dt = self.activity.tick()
        if not dt:
            return
        for t in self.tasks.values():
            before, self._bytes_before[t.id] = self._bytes_before.get(t.id), t.downloaded_bytes
            if t.status is DownloadStatus.DOWNLOADING and before is not None and t.downloaded_bytes >= before:
                if t.downloaded_bytes > before or t.moved:
                    t.seconds += dt
                t.moved += t.downloaded_bytes - before
                t.fastest = max(t.fastest, t.speed)

    def _speed_limit(self) -> tuple[int, bool]:
        """The limit in force for what is downloading now, in bytes/s (0: none), and whether a game being played is
        what sets it."""
        s = self.settings.settings
        kinds = {t.kind for t in self.tasks.values() if t.status in ACTIVE}
        limits = [k for kind, k in ((DownloadKind.HTTP, s.http_speed_limit_kbps),
                                    (DownloadKind.TORRENT, s.torrent_download_limit_kbps)) if kind in kinds]
        play = int(s.play_speed_limit_kbps or 0) if self._playing else 0
        each = [min(x for x in (k, play) if x > 0) if (k or play) else 0 for k in limits]
        by_game = bool(play) and any(not k or play < k for k in limits)
        return (0 if not each or 0 in each else sum(each) * 1024), by_game

    def _why(self, active: list[DownloadTask], waits_until: str | None, unpacking: int) -> dict | None:
        now = time.time()
        limit, for_game = self._speed_limit()
        return act.reason(act.Situation(
            net=self.activity.speeds()[0], fastest=self.activity.fastest, disk_wait=self.activity.disk_wait,
            active=len(active), waits_until=waits_until, unpacking=unpacking, limit=limit,
            from_sites=sum(1 for t in active if t.kind is DownloadKind.HTTP and now - (t.started_at or now) > 15
                           and t.status is DownloadStatus.DOWNLOADING),
            for_game=for_game))

    def overview(self, unpacking: int = 0) -> dict:
        """What the Downloads page's top shows: the speeds, their last two minutes, and why it is not faster."""
        s = self.summary()
        active = [t for t in self.tasks.values() if t.status in ACTIVE]
        return {**self.activity.snapshot(), "reason": self._why(active, s["waits_until"], unpacking)}

    def wake(self) -> None:
        self._wake.set()

    def _active_count(self) -> int:
        return sum(1 for t in self.tasks.values() if t.status in ACTIVE)

    def _schedule(self) -> None:
        slots = self.slots
        with slots.lock:
            if self._limit_changed:
                self._limit_changed = False
                self._trim(self._active_count() + slots.browser_running - self.max_concurrent)
            slots.queue_running = self._active_count()
            if self.waits_for_hours():
                return                            # nothing starts outside the download hours
            free = self.max_concurrent - slots.queue_running - slots.browser_running - slots.browser_waiting
            if free <= 0:
                return
            queued = queue_order.in_order(t for t in self.tasks.values() if t.status is DownloadStatus.QUEUED
                                          and t.id not in self._jobs)
            for task in queued[:free]:
                self._start(task)
            slots.queue_running = self._active_count()

    def _trim(self, over: int) -> None:
        """The limit was lowered: the last ``over`` downloads go back into the queue and continue from where they are
        when it is their turn. One whose host cannot continue a download would lose everything: it is finished."""
        for task in sorted((t for t in self.tasks.values() if t.status in ACTIVE),
                           key=lambda t: (t.priority, -t.id)):
            if over <= 0:
                return
            if task.status in (DownloadStatus.CHECKING, DownloadStatus.VERIFYING) or \
                    (task.kind is DownloadKind.HTTP and task.downloaded_bytes and task.resumable is False):
                continue
            self._requeue(task, "Waiting for its turn")
            log.info("download %s back in the queue: %d at once", task.id, self.max_concurrent)
            over -= 1

    def _start(self, task: DownloadTask) -> None:
        task.started_at = task.started_at or time.time()
        task.error = None
        if task.kind is DownloadKind.HTTP:
            task.status = DownloadStatus.DOWNLOADING
            task.status_detail = "Connecting…"
            self._jobs[task.id] = asyncio.create_task(self._run_http(task), name=f"http-{task.id}")
        else:
            if self.torrents is None:
                self._fail(task, "The torrent engine is not available.")
                return
            try:
                if task.id in self.torrents.handles:
                    self.torrents.resume(task)
                else:
                    self.torrents.add(task)
            except TorrentError as exc:
                self._fail(task, str(exc))
                return
        self._persist(task, force=True)
        self._publish(task, force=True)

    async def _run_http(self, task: DownloadTask) -> None:
        try:
            # The engine spaces out byte checkpoints itself. Never throttle the first response
            # (filename, validators) or the transition to verification after a short transfer.
            path = await self.http.run(task, self._publish, lambda t: self._persist(t, force=True))
        except asyncio.CancelledError:
            task.speed = 0.0
            self._persist(task, force=True)
            self._publish(task, force=True)
            return
        except DownloadError as exc:
            self._fail(task, str(exc))
            return
        except Exception as exc:  # unexpected: keep the app alive, record it
            log.exception("download %s crashed", task.id)
            self._fail(task, f"Unexpected error: {type(exc).__name__}: {exc}")
            return
        finally:
            self._jobs.pop(task.id, None)
            self.wake()
        await self._complete(task, path)

    def _poll_torrents(self) -> None:
        assert self.torrents is not None
        events = self.torrents.poll()
        now = time.monotonic()
        for name, task in events:
            if name == "completed":
                if not self.settings.settings.torrent_seed_after_complete:
                    self.torrents.request_resume_data(task)
                self._spawn_post(self._complete(task, self.torrents.content_path(task)))
            elif name == "failed":
                self.torrents.pause(task)
                self._fail(task, task.error or "Torrent failed")
            elif name in ("metadata", "resume_data"):
                self._persist(task, force=True)
            self._publish(task, force=name != "updated")
            if name == "updated":
                self._persist(task)
        if now - self._last_resume_save > 60:
            self._last_resume_save = now
            for task in self.tasks.values():
                if task.kind is DownloadKind.TORRENT and task.status in ACTIVE:
                    self.torrents.request_resume_data(task)

    def _spawn_post(self, coro) -> None:
        job = asyncio.create_task(coro)
        self._post_jobs.add(job)

        def done(t: asyncio.Task) -> None:
            self._post_jobs.discard(t)
            if not t.cancelled() and t.exception() is not None:   # (never lost silently)
                log.error("after-download step failed", exc_info=t.exception())
        job.add_done_callback(done)

    async def _complete(self, task: DownloadTask, content: Path | None) -> None:
        task.status = DownloadStatus.COMPLETED
        task.completed_at = task.completed_at or time.time()
        task.speed = 0.0
        task.eta = None
        if task.kind is DownloadKind.HTTP:
            task.downloaded_bytes = task.total_bytes or task.downloaded_bytes
            content = Path(task.dest_dir) / task.filename if task.filename else None
        if task.kind is DownloadKind.TORRENT and self.torrents and not self.settings.settings.torrent_seed_after_complete:
            await asyncio.sleep(0.5)          # let the resume-data alert arrive
            self.torrents.flush_alerts()
            self.torrents.remove(task, delete_files=False)
        self._persist(task, force=True)
        self._publish(task, force=True)
        self.emit("download_completed", task.snapshot())
        self.emit("notify", ("Download finished", task.title))
        self.log_event("info", "download", f"Completed: {task.title}", str(task.id))
        if self.on_completed:
            self.finishing.add(task.id)
            try:
                await self.on_completed(task, content)
            except Exception:
                log.exception("post-processing failed for download %s", task.id)
            finally:
                self.finishing.discard(task.id)
            self._persist(task, force=True)       # (a part's file may have been given its proper name)
        self.wake()

    def _fail(self, task: DownloadTask, message: str) -> None:
        task.status = DownloadStatus.FAILED
        task.error = message
        task.status_detail = None
        task.speed = task.upload_speed = 0.0
        self._persist(task, force=True)
        self._publish(task, force=True)
        self.log_event("error", "download", f"{task.title}: {message}", str(task.id))
        self.emit("notify", ("Download failed", f"{task.title}: {message}"))
        self.wake()

    def _persist(self, task: DownloadTask, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_persist.get(task.id, 0) < 5:
            return
        self._last_persist[task.id] = now
        if task.id in self.tasks:
            self.repo.update(task)

    def _publish(self, task: DownloadTask, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_emit.get(task.id, 0) < 0.4:
            return
        self._last_emit[task.id] = now
        self.emit("download_updated", task.snapshot())

    # ------------------------------------------------------------- commands
    def _get(self, task_id: int) -> DownloadTask:
        try:
            return self.tasks[task_id]
        except KeyError:
            raise DownloadCommandError("Download not found.") from None

    def _check_dest(self, dest_dir: str) -> Path:
        p = Path(dest_dir).expanduser()
        if not p.is_absolute():
            raise DownloadCommandError("Choose an absolute destination folder.")
        try:
            p.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DownloadCommandError(f"Cannot use {p}: {exc.strerror or exc}") from exc
        if not os.access(p, os.W_OK):
            raise DownloadCommandError(f"The folder {p} is not writable.")
        return p

    def _register(self, task: DownloadTask) -> dict:
        self.repo.insert(task)
        self.tasks[task.id] = task
        self._publish(task, force=True)
        self.log_event("info", "download", f"Queued: {task.title}", str(task.id))
        self.wake()
        return task.snapshot()

    async def add_http(self, url: str, *, title: str, dest_dir: str, filename: str | None = None,
                       size: int | None = None, checksum: str | None = None, referer: str | None = None,
                       game_id: str | None = None, source: str | None = None, source_url: str | None = None,
                       archive_password: str | None = None, auto_extract: bool = True,
                       extract_dest: str | None = None, priority: int = 0) -> dict:
        try:
            validate_url(url, allow_private=getattr(self.client, "allow_private", False))
        except UnsafeURLError as exc:
            raise DownloadCommandError(f"Invalid download URL: {exc}") from exc
        for t in self.tasks.values():
            if t.uri == url and not t.status.is_finished:
                raise DuplicateDownloadError(f"'{t.title}' is already in the download list.")
        dest = self._check_dest(dest_dir)
        if size:
            try:
                ensure_free_space(dest, size)
            except InsufficientSpaceError as exc:
                raise DownloadCommandError(str(exc)) from exc
        task = DownloadTask(kind=DownloadKind.HTTP, title=title, uri=url, dest_dir=str(dest),
                            filename=safe_filename(filename) if filename else None, total_bytes=size,
                            expected_checksum=checksum, referer=referer, game_id=game_id, source=source,
                            source_url=source_url, archive_password=archive_password, auto_extract=auto_extract,
                            extract_dest=extract_dest, priority=priority)
        return self._register(task)

    async def add_torrent(self, *, title: str, dest_dir: str, torrent_bytes: bytes | None = None,
                          magnet: str | None = None, selected_files: list[int] | None = None,
                          game_id: str | None = None, source: str | None = None, source_url: str | None = None,
                          archive_password: str | None = None, auto_extract: bool = True,
                          extract_dest: str | None = None, priority: int = 0) -> dict:
        if self.torrents is None:
            raise DownloadCommandError("The torrent engine is not available.")
        if bool(torrent_bytes) == bool(magnet):
            raise DownloadCommandError("Provide either a .torrent file or a magnet link.")
        dest = self._check_dest(dest_dir)
        files: list[TorrentFile] = []
        torrent_path = None
        try:
            if torrent_bytes:
                meta = inspect_torrent(torrent_bytes)
                info_hash = meta.info_hash
                files = meta.files
                if selected_files is not None:
                    selected_files = sorted({i for i in selected_files if 0 <= i < len(files)})
                    if not selected_files:
                        raise DownloadCommandError("Select at least one file to download.")
                wanted = sum(f.size for f in files if selected_files is None or f.index in selected_files)
                ensure_free_space(dest, wanted)
                total = wanted
                title = title or meta.name
            else:
                assert magnet
                if not magnet.startswith("magnet:?"):
                    raise DownloadCommandError("Not a magnet link.")
                info_hash = magnet_info_hash(magnet)
                total = None
        except TorrentError as exc:
            raise DownloadCommandError(str(exc)) from exc
        except InsufficientSpaceError as exc:
            raise DownloadCommandError(str(exc)) from exc
        for t in self.tasks.values():
            if t.info_hash == info_hash and t.status is not DownloadStatus.CANCELLED:
                raise DuplicateDownloadError(f"This torrent is already in the download list ('{t.title}').")
        if torrent_bytes:
            torrent_path = str(self.torrents.store_torrent_file(torrent_bytes, info_hash))
        task = DownloadTask(kind=DownloadKind.TORRENT, title=title or info_hash, uri=magnet or torrent_path,
                            dest_dir=str(dest), info_hash=info_hash, torrent_file=torrent_path,
                            selected_files=selected_files, total_bytes=total, game_id=game_id, source=source,
                            source_url=source_url, archive_password=archive_password, auto_extract=auto_extract,
                            extract_dest=extract_dest, priority=priority)
        for f in files:
            if selected_files is not None and f.index not in selected_files:
                f.priority = 0
        task.files = files
        return self._register(task)

    async def add_from_text(self, text: str, *, dest_dir: str, title: str | None = None,
                            auto_extract: bool = True) -> dict:
        """User-entered link: magnet, URL of a .torrent file, or a direct file URL."""
        text = text.strip()
        if text.startswith("magnet:?"):
            return await self.add_torrent(title=title or "", magnet=text, dest_dir=dest_dir, auto_extract=auto_extract)
        try:
            validate_url(text, allow_private=getattr(self.client, "allow_private", False))
        except UnsafeURLError as exc:
            raise DownloadCommandError(f"Not a valid link: {exc}") from exc
        if text.lower().split("?")[0].endswith(".torrent") and self.client is not None:
            res = await self.client.fetch(text, max_bytes=16 * 1024 * 1024, polite=False)
            if res.status != 200:
                raise DownloadCommandError(f"Could not fetch the .torrent file (HTTP {res.status}).")
            return await self.add_torrent(title=title or "", torrent_bytes=res.content, dest_dir=dest_dir,
                                          auto_extract=auto_extract)
        name = title or text.split("?")[0].rstrip("/").rsplit("/", 1)[-1] or "download"
        return await self.add_http(text, title=name, dest_dir=dest_dir, auto_extract=auto_extract)

    async def pause(self, task_id: int) -> dict:
        task = self._get(task_id)
        if task.status.is_finished:
            raise DownloadCommandError("This download has already finished.")
        if task.kind is DownloadKind.HTTP:
            task.status = DownloadStatus.PAUSED
            task.status_detail = None
            job = self._jobs.get(task_id)
            if job:
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
        else:
            if self.torrents and task_id in self.torrents.handles:
                self.torrents.pause(task)
            task.status = DownloadStatus.PAUSED
        task.speed = 0.0
        self._persist(task, force=True)
        self._publish(task, force=True)
        self.wake()
        return task.snapshot()

    async def resume(self, task_id: int) -> dict:
        task = self._get(task_id)
        if task.status not in (DownloadStatus.PAUSED, DownloadStatus.QUEUED):
            raise DownloadCommandError("Only paused downloads can be resumed.")
        task.status = DownloadStatus.QUEUED
        task.status_detail = None
        self._persist(task, force=True)
        self._publish(task, force=True)
        self.wake()
        return task.snapshot()

    async def retry(self, task_id: int) -> dict:
        task = self._get(task_id)
        if task.status not in (DownloadStatus.FAILED, DownloadStatus.CANCELLED):
            raise DownloadCommandError("Only failed or cancelled downloads can be retried.")
        task.status = DownloadStatus.QUEUED
        task.error = None
        task.status_detail = None
        task.completed_at = None
        self._persist(task, force=True)
        self._publish(task, force=True)
        self.wake()
        return task.snapshot()

    async def cancel(self, task_id: int, delete_partial: bool = True) -> dict:
        task = self._get(task_id)
        if task.status is DownloadStatus.COMPLETED:
            raise DownloadCommandError("Completed downloads cannot be cancelled; remove them instead.")
        job = self._jobs.get(task_id)
        task.status = DownloadStatus.CANCELLED
        if job:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
        if task.kind is DownloadKind.HTTP and delete_partial:
            part = self.http.part_path(task)
            if part and part.exists() and is_within(part, task.dest_dir):
                part.unlink()
            task.downloaded_bytes = 0
        if task.kind is DownloadKind.TORRENT and self.torrents:
            self.torrents.remove(task, delete_files=delete_partial)
            task.resume_data = None
        task.speed = 0.0
        self._persist(task, force=True)
        self._publish(task, force=True)
        self.wake()
        self._gone(task)
        return task.snapshot()

    def _gone(self, task: DownloadTask) -> None:
        if self.on_gone is not None:
            try:
                self.on_gone(task)
            except Exception:
                log.exception("after download %s was cancelled", task.id)

    def unfinished_files(self, game_id: str | None) -> list[str]:
        """Names of this game's files that are still on their way, here or in the in-app browser. (A failed one counts
        only as missing: it may never come.)"""
        ours = [t.filename for t in list(self.tasks.values()) if t.game_id == game_id and t.filename
                and (t.status in ACTIVE or t.status in (DownloadStatus.QUEUED, DownloadStatus.PAUSED))]
        return ours + [name for gid, name in self.slots.browser_files if gid == game_id]

    def content_path(self, task_id: int) -> Path | None:
        """The file or folder this download wrote (what Remove + "delete files" deletes)."""
        task = self._get(task_id)
        if task.kind is DownloadKind.TORRENT and self.torrents:
            return self.torrents.content_path(task)
        return Path(task.dest_dir) / task.filename if task.filename else None

    async def remove(self, task_id: int, delete_files: bool = False) -> list[str]:
        """Remove from the list. With ``delete_files`` the downloaded file/folder is deleted too —
        but only the exact content of this download inside its destination folder."""
        task = self._get(task_id)
        deleted: list[str] = []
        content = self.content_path(task_id)
        if not task.status.is_finished:
            await self.cancel(task_id, delete_partial=delete_files)
        if delete_files and content is not None and content.exists():
            dest = Path(task.dest_dir)
            if is_within(content, dest) and Path(os.path.realpath(content)) != Path(os.path.realpath(dest)):
                # in a thread: a game's thousands of files took seconds, and every download and the UI waited
                await asyncio.to_thread(shutil.rmtree if content.is_dir() else Path.unlink, content)
                deleted.append(str(content))
            else:
                raise DownloadCommandError("Refusing to delete files outside the download folder.")
        if task.kind is DownloadKind.TORRENT and self.torrents:
            self.torrents.remove(task)
            if task.torrent_file and Path(task.torrent_file).exists() and \
                    is_within(task.torrent_file, self.torrents.torrents_dir):
                others = [t for t in self.tasks.values() if t.id != task.id and t.torrent_file == task.torrent_file]
                if not others:
                    Path(task.torrent_file).unlink(missing_ok=True)
        self.tasks.pop(task_id, None)
        self.repo.delete(task_id)
        self.emit("download_removed", task_id)
        self.wake()
        return deleted

    async def set_priority(self, task_id: int, priority: int) -> dict:
        task = self._get(task_id)
        task.priority = max(-10, min(10, int(priority)))
        if self.torrents and task.kind is DownloadKind.TORRENT:
            self.torrents.set_priority(task, task.priority > 0)
        self._persist(task, force=True)
        self._publish(task, force=True)
        self.wake()
        return task.snapshot()

    def _unfinished(self) -> list[DownloadTask]:
        return [t for t in self.tasks.values() if not t.status.is_finished]

    async def move(self, task_id: int, to: int) -> dict:
        """Give a download another place in the list (0: first). What is running keeps running; the order says what
        starts next."""
        task = self._get(task_id)
        if task.status.is_finished:
            raise DownloadCommandError("This download has already finished.")
        for t in queue_order.move(self._unfinished(), task, int(to)):
            self._persist(t, force=True)
            self._publish(t, force=True)
        self.wake()
        return task.snapshot()

    async def first(self, task_id: int) -> dict:
        """ "Do this first": to the top of the list, and started now — the last one running makes room for it."""
        task = self._get(task_id)
        await self.move(task_id, 0)
        if task.status is DownloadStatus.PAUSED:
            await self.resume(task_id)
        if task.status is DownloadStatus.QUEUED and not self.waits_for_hours():
            with self.slots.lock:
                self._trim(self._active_count() + self.slots.browser_running + 1 - self.max_concurrent)
        self.wake()
        return task.snapshot()

    async def set_files(self, task_id: int, selected: list[int] | None) -> dict:
        task = self._get(task_id)
        if task.kind is not DownloadKind.TORRENT:
            raise DownloadCommandError("File selection only applies to torrents.")
        if selected is not None and not selected:
            raise DownloadCommandError("Select at least one file.")
        if self.torrents:
            self.torrents.set_file_selection(task, selected)
        task.selected_files = selected
        for f in task.files:
            f.priority = 4 if selected is None or f.index in selected else 0
        if task.files:
            task.total_bytes = sum(f.size for f in task.files if f.priority)
        if task.status is DownloadStatus.COMPLETED and task.total_bytes and task.downloaded_bytes < task.total_bytes:
            task.status = DownloadStatus.QUEUED
        self._persist(task, force=True)
        self._publish(task, force=True)
        self.wake()
        return task.snapshot()

    async def recheck(self, task_id: int) -> dict:
        task = self._get(task_id)
        if task.kind is not DownloadKind.TORRENT or self.torrents is None:
            raise DownloadCommandError("Only torrents can be re-checked.")
        if task_id not in self.torrents.handles:
            self.torrents.add(task, paused=False)
        try:
            self.torrents.recheck(task)
        except TorrentError as exc:
            raise DownloadCommandError(str(exc)) from exc
        task.status = DownloadStatus.CHECKING
        self._publish(task, force=True)
        return task.snapshot()

    async def change_destination(self, task_id: int, dest_dir: str) -> dict:
        task = self._get(task_id)
        if task.status in ACTIVE or task.downloaded_bytes > 0:
            raise DownloadCommandError("The destination can only be changed before any data was downloaded.")
        task.dest_dir = str(self._check_dest(dest_dir))
        self._persist(task, force=True)
        self._publish(task, force=True)
        return task.snapshot()

    # --------------------------------------------------------------- query
    def snapshot_all(self) -> list[dict]:
        return [t.snapshot() for t in sorted(self.tasks.values(), key=lambda t: t.id)]

    def order(self) -> list[int]:
        """The unfinished downloads, first to last."""
        return [t.id for t in queue_order.in_order(self._unfinished())]

    def summary(self) -> dict:
        active = [t for t in self.tasks.values() if t.status in ACTIVE]
        pending = active + [t for t in self.tasks.values() if t.status is DownloadStatus.QUEUED]
        total = sum(t.total_bytes or 0 for t in pending)
        done = sum(min(t.downloaded_bytes or 0, t.total_bytes or 0) for t in pending)
        speed = sum(t.speed for t in active)
        return {"active": len(active), "queued": len(pending) - len(active),
                "speed": speed, "upload": sum(t.upload_speed for t in self.tasks.values()),
                "speed_text": format_bytes(speed) + "/s",
                # all running and queued downloads together (the taskbar's progress, the tray's tooltip)
                "progress": done / total if total else None,
                "eta": (total - done) / speed if total and speed > 0 else None,
                # downloads wait for the download hours (Settings → Advanced settings → Downloads)
                "waits_until": self.settings.settings.download_from if pending and self.waits_for_hours() else None,
                "limited_for_game": bool(self._playing and getattr(self.settings.settings,
                                                                   "play_speed_limit_kbps", 0))}

    def apply_settings(self, key: str, value: Any) -> None:
        if key in ("http_speed_limit_kbps", "play_speed_limit_kbps", "torrent_download_limit_kbps"):
            self._apply_rates()
        elif key in ("download_hours", "download_from", "download_to"):
            self.wake()
        elif key == "http_max_retries":
            self.http.max_retries = int(value)
        elif key == "max_concurrent_downloads":
            self._limit_changed = True
            self.wake()
        elif self.torrents and key.startswith("torrent_"):
            self._apply_rates()                   # (keeps the "while playing" limit in force)
