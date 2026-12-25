"""New versions of installed games: looking for them on the games' pages, and downloading one over the old one.

``updates`` compares versions; the download goes the way every download goes, and the installer
(``installation.pipeline``) puts it over the game its Library entry says is ``updating`` — after backing its saves up."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from ezgd.catalog.models import Game, MethodKind
from ezgd.core.fsutil import safe_dirname
from ezgd.core.settings import SettingsStore
from ezgd.database.repositories import GameRepository
from ezgd.installation.pipeline import PostProcessor
from ezgd.installation.volumes import volume_info
from ezgd.library import updates
from ezgd.library.manager import LibraryManager
from ezgd.library.models import LibraryEntry, LibraryStatus
from ezgd.sources.base import SourceError
from ezgd.sources.registry import SourceRegistry

log = logging.getLogger(__name__)


class GameUpdates:
    EVERY = 6 * 3600                         # installed games' pages are read again this often

    def __init__(self, settings: SettingsStore, library: LibraryManager, games: GameRepository,
                 registry: SourceRegistry, post: PostProcessor, emit: Callable[[str, Any], None], *,
                 prepare: Callable[[str, int], Awaitable[dict]], start: Callable[..., Awaitable[dict]],
                 extractions: Callable[[int], list[dict]]):
        """``prepare`` / ``start``: resolve one of a game's download methods, and start that download;
        ``extractions``: what was unpacked for a Library entry."""
        self.settings = settings
        self.library = library
        self.games = games
        self.registry = registry
        self.post = post
        self.emit = emit
        self._prepare = prepare
        self._start = start
        self._extractions = extractions

    def ensure_release(self, e: LibraryEntry) -> dict:
        """Games installed before update checks existed: what is installed, from their archives' names."""
        if (e.release or {}).get("version"):
            return e.release
        names = [Path(r["archive"]).name for r in self._extractions(e.id)]
        g = self.games.get(e.game_id) if e.game_id else None
        rel = updates.installed_release(names, g.version if g else None)
        if rel:
            rel["assumed"] = rel.get("from") == "page"
            e.release = {**(e.release or {}), **rel}
            self.library.repo.update(e)
        return e.release or {}

    async def check(self, entry_id: int | None = None, manual: bool = False) -> list[dict]:
        """Re-read installed games' pages and compare versions. ``manual``: the user asked (every source is read;
        in the background only sources that allow it)."""
        entries = [self.library.get(entry_id)] if entry_id is not None else await asyncio.to_thread(self.library.all)
        out = []
        to_update: list[tuple[int, Game]] = []
        for e in entries:
            if not e.game_id or e.status not in (LibraryStatus.INSTALLED, LibraryStatus.EXTRACTED):
                continue
            g = self.games.get(e.game_id)
            adapter = self.registry.adapters.get(g.source) if g else None
            if g is None or adapter is None or not self.registry.enabled.get(adapter.id, True):
                continue
            if not manual and not adapter.info.background_ok:
                continue
            rel = self.ensure_release(e)
            if not rel.get("version"):
                continue
            try:
                fresh = await self.registry.details(g)
            except Exception as exc:
                log.info("update check of %s failed: %s", e.title, exc)
                out.append({"entry_id": e.id, "title": e.title, "error": str(exc)})
                continue
            latest = updates.parse_version(fresh.version) or fresh.version
            new = updates.checked(rel, latest, fresh.updated_at)
            if rel.get("assumed") and not rel.get("checked_at"):
                # the installed version was only known from the page: this first look is the baseline
                new["version"] = new.get("latest") or new.get("version")
                new["status"] = updates.CURRENT
            e = self.library.get(e.id)
            auto = (new["status"] == updates.UPDATE and self.settings.settings.auto_update_games
                    and not (e.release or {}).get("updating") and (e.release or {}).get("auto_tried") != new.get("latest"))
            if auto:
                new["auto_tried"] = new.get("latest")
                new["notified"] = new.get("latest")         # (the automatic update says so itself)
                to_update.append((e.id, fresh))
            elif (e.release or {}).get("auto_tried"):
                new["auto_tried"] = e.release["auto_tried"]
            if new["status"] == updates.UPDATE and new.get("notified") != new.get("latest"):
                new["notified"] = new.get("latest")
                self.emit("notify", ("Update available", f"{e.title}: version {new['latest']} is out on "
                                                         f"{adapter.info.name} (you have {new['version']}). Open the "
                                                         "game in your Library to update — your saves are kept.",
                                     {"library": e.id}))
            if (e.release or {}).get("updating"):
                new["updating"] = True
                new["update_started_at"] = e.release.get("update_started_at")
            e.release = new
            self.library.repo.update(e)
            self.emit("library_changed", e.id)
            out.append({"entry_id": e.id, "title": e.title, "status": new["status"],
                        "installed": new.get("version"), "latest": new.get("latest"),
                        "text": updates.describe(new)})
        for eid, fresh in to_update:
            try:
                await self.auto_update(eid, fresh)
            except Exception as exc:                   # one game failing must not stop the others
                log.warning("automatic update of entry %s failed: %s", eid, exc)
        return out

    async def auto_update(self, entry_id: int, game: Game) -> dict | None:
        """Settings → Install them automatically: download the new version from the game's page and install it over
        the old one — the same path as pressing Update (saves backed up first). Only in-app downloads (torrent
        preferred, it resumes); a running game, browser-only links or multi-part sets are left to the user (they get
        the usual "update available" message)."""
        e = self.library.get(entry_id)
        latest = (e.release or {}).get("latest") or game.version or "a new version"

        def tell(why: str) -> None:
            self.emit("notify", ("Update available", f"{e.title}: version {latest} is out — {why} Open the game in "
                                                     "your Library to update it.", {"library": e.id}))
        if self.library.is_running(entry_id):
            tell("it was not updated automatically because it is running.")
            return None
        methods = list(enumerate(game.download_methods or []))
        usable = [(i, m) for i, m in methods if m.supported and m.kind in (MethodKind.TORRENT, MethodKind.DIRECT)
                  and volume_info(m.file_name or m.label.split("—")[-1].strip()) is None]
        usable.sort(key=lambda im: 0 if im[1].kind == MethodKind.TORRENT else 1)
        if not usable:
            tell("its page only offers downloads that need a browser (or come in parts).")
            return None
        info = await self.begin(entry_id)
        last_error = None
        for idx, _m in usable:
            s = self.settings.settings
            game_dir = Path(s.install_dir or Path.home() / "Games") / safe_dirname(game.title)
            dest = game_dir if s.downloads_in_game_folder else Path(s.download_dir or Path.home() / "Downloads")
            try:
                prep = await self._prepare(game.id, idx)
                snap = await self._start(prep["token"], str(dest), auto_extract=True)
            except Exception as exc:                    # this mirror did not resolve or start: the next one
                last_error = exc
                continue
            log.info("automatic update of %s to %s started (download %s)", e.title, latest, snap.get("id"))
            self.emit("notify", ("Updating " + e.title, f"Version {latest} is downloading by itself and will be "
                                 "installed over your game — your saves are backed up first.", {"library": e.id}))
            return {**info, "download": snap}
        await self.cancel(entry_id)
        tell(f"the automatic download did not start ({last_error}).")
        return None

    async def run(self) -> None:
        await asyncio.sleep(180)
        while True:
            if self.settings.settings.check_game_updates:
                try:
                    await self.check()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("game update check failed")
            await asyncio.sleep(self.EVERY)

    async def begin(self, entry_id: int) -> dict:
        """The user wants the new version: the next download (or import) of this game goes over the installed one."""
        e = self.library.get(entry_id)
        if not e.game_id:
            raise SourceError("This game is not linked to a game page, so the app cannot download its update.")
        if self.library.is_running(entry_id):
            raise SourceError("Quit the game before updating it.")
        rel = dict(e.release or {})
        rel["updating"] = True
        rel["update_started_at"] = time.time()
        e.release = rel
        self.library.repo.update(e)
        self.emit("library_changed", e.id)
        dest = await asyncio.to_thread(self.post.update_dest, e)
        return {"entry_id": e.id, "game_id": e.game_id, "title": e.title, "dest": str(dest) if dest else None,
                "installed": rel.get("version"), "latest": rel.get("latest")}

    async def cancel(self, entry_id: int) -> None:
        e = self.library.get(entry_id)
        e.release = {k: v for k, v in (e.release or {}).items() if k not in ("updating", "update_started_at")}
        self.library.repo.update(e)
        self.emit("library_changed", e.id)
