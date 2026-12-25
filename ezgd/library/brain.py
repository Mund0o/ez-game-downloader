"""Local Super Deep analysis. Proposals have no direct access to game files or the network."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import threading
import time

from ezgd.library import brain_runtime, repair_state, script_repair
from ezgd.sources.base import SourceError

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    size: int
    sha: str


MINI = Asset("minilm.gguf",
             "https://huggingface.co/second-state/All-MiniLM-L6-v2-Embedding-GGUF/resolve/"
             "544f204f2eaa2d71361ffc74d6df7170285b286a/all-MiniLM-L6-v2-Q8_0.gguf", 25008064,
             "263215c3cadd6e16740741a7624ab4cbb6c8e777688bd5331ecfbf5681c2f8ed")
QWEN = Asset("qwen3.gguf",
             "https://huggingface.co/ggml-org/Qwen3-1.7B-GGUF/resolve/"
             "daeb8e2d528a760970442092f6bf1e55c3b659eb/Qwen3-1.7B-Q4_K_M.gguf", 1282439264,
             "d2387ca2dbfee2ffabce7120d3770dadca0b293052bc2f0e138fdc940d9bc7b5")
RELEASE = "https://github.com/ggml-org/llama.cpp/releases/download/b9000/llama-b9000-bin-"
LINUX = Asset("runtime.tar.gz", RELEASE + "ubuntu-x64.tar.gz", 13932900,
              "4cd8ffbb0425c49c50b56ff6b3d0a9add9ad1ae469611b9edd038e20d6cdab36")
WINDOWS = Asset("runtime.zip", RELEASE + "win-cpu-x64.zip", 15918662,
                "8294e287933d3212aa93a32e1ceb800722bede14d9692d405679d4ba77cf05db")


def assets():
    if platform.machine().lower() not in {"x86_64", "amd64"} or sys.platform not in {"linux", "win32"}:
        return ()
    return (WINDOWS if os.name == "nt" else LINUX, MINI, QWEN)


def external_play(data):
    """Steam's separate --play process can start without going through the desktop window."""
    root = data / "brain"
    if root.is_dir() and not root.is_symlink():
        try:
            if (root / "play").is_symlink():
                return
            (root / "play").touch()
            limit = time.monotonic() + 2
            while (root / "busy").exists() and time.monotonic() < limit:
                time.sleep(.04)
        except OSError:
            pass


class Brain:
    def __init__(self, core):
        self.core = core
        self.root = core.paths.data / "brain"
        self.package = self.root / "v1"
        self.assets = assets()
        self.total = sum(a.size for a in self.assets)
        self.task = self.proc = None
        self.lock = threading.Lock()
        self.activity = self.note = ""
        self.done = 0
        self.cooldown = 0.
        self.verified = None
        self.loop = asyncio.get_running_loop()
        self.closed = False
        self.installing = False
        self.generation = 0

    def _asset_stamp(self, asset):
        file = self.package / asset.name
        st = file.lstat()
        if file.is_symlink() or not file.is_file() or st.st_nlink != 1 or st.st_size != asset.size:
            raise OSError("Incomplete package")
        return [asset.sha, st.st_size, st.st_ino, st.st_mtime_ns, st.st_ctime_ns]

    def fingerprint(self):
        if self.root.is_symlink() or self.package.is_symlink():
            raise OSError("Linked package directory")
        return {asset.name: self._asset_stamp(asset) for asset in self.assets}

    def installed(self):
        try:
            marker = self.package / "ready.json"
            return bool(self.assets and not marker.is_symlink() and marker.is_file()
                        and marker.stat().st_size <= 4096 and self.fingerprint() == repair_state.read(marker))
        except OSError:
            return False

    def require(self):
        if not self.installed():
            raise SourceError("Install what is needed for The Brain before running Super Deep.")

    def status(self):
        return dict(installed=self.installed(), enabled=self.core.settings.settings.brain_enabled,
                    supported=bool(self.assets), total=self.total, done=self.done,
                    activity=self.activity, note=self.note, installing=self.installing)

    def notify(self):
        self.core.emit("brain", self.status())

    def idle(self):
        if self.closed or time.monotonic() < self.cooldown:
            return False
        try:
            if self.core.library.running_ids():
                return False
            try:
                return time.time() - (self.root / "play").stat().st_mtime > 15
            except FileNotFoundError:
                return True
        except (OSError, ValueError, TypeError):
            return False

    def start(self, cmd, **kwargs):
        with self.lock:
            if not self.idle() or self.task is None or self.task.cancelling():
                raise asyncio.CancelledError
            self.proc = subprocess.Popen(cmd, **kwargs)
            return self.proc

    def stop(self, proc):
        with self.lock:
            if proc is self.proc:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
                self.proc = None

    def before_play(self):
        # Called on the launcher thread. Reap the worker before the game can be spawned.
        self.cooldown = time.monotonic() + 15
        self.generation += 1
        task = self.task
        if task:
            self.loop.call_soon_threadsafe(task.cancel)
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()

    async def cancel(self):
        self.generation += 1
        task = self.task
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self, activity, work, *, installing=False):
        if self.task or not self.idle():
            raise SourceError("Wait until all games and other checks have stopped.")
        if self.root.is_symlink() or self.package.is_symlink():
            raise SourceError("Choose an unlinked data folder for The Brain.")
        generation = self.generation
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        marker = self.root / "busy"
        if marker.is_symlink():
            raise SourceError("Unexpected link in The Brain installation.")
        marker.touch()
        self.installing = installing
        self.activity, self.note = activity, ""
        self.task = asyncio.create_task(work())
        try:
            self.notify()
            while not self.task.done():
                await asyncio.wait([self.task], timeout=.15)
                if not self.idle():
                    self.task.cancel()
            result = await self.task
            if generation != self.generation or not self.idle():
                raise asyncio.CancelledError
            return result
        finally:
            if not self.task.done():
                await self.cancel()
            self.installing = False
            self.task = None
            self.activity = ""
            marker.unlink(missing_ok=True)
            self.notify()

    async def _digest(self, path, sha):
        h = hashlib.sha256()
        with path.open("rb") as f:
            start = os.fstat(f.fileno())
            while data := await asyncio.to_thread(f.read, 2**20):
                h.update(data)
            end = os.fstat(f.fileno())
        return (h.hexdigest() == sha and start.st_nlink == end.st_nlink == 1
                and start.st_mtime_ns == end.st_mtime_ns and start.st_ctime_ns == end.st_ctime_ns
                and not path.is_symlink() and os.path.samestat(end, path.lstat()))

    async def _fetch(self, asset, completed):
        self.done = completed
        self.notify()
        dest = self.package / asset.name
        part = dest.with_suffix(dest.suffix + ".part")
        if dest.is_symlink() or part.is_symlink():
            raise SourceError("Unexpected link in The Brain installation.")
        if dest.exists() and dest.stat().st_size == asset.size and await self._digest(dest, asset.sha):
            return
        if part.exists() and (not part.is_file() or part.stat().st_nlink != 1):
            raise SourceError("Invalid partial download.")
        offset = part.stat().st_size if part.exists() else 0
        if offset == asset.size and await self._digest(part, asset.sha):
            os.replace(part, dest)
            return
        if offset >= asset.size:
            part.unlink()
            offset = 0
        if shutil.disk_usage(self.package).free < asset.size - offset + 96 * 2**20:
            raise SourceError("Free up space to install The Brain.")
        headers = {"Accept-Encoding": "identity"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        async with self.core.client.stream(asset.url, headers=headers) as response:
            if response.status_code == 200:
                offset = 0
            elif (response.status_code != 206 or response.headers.get("Content-Range") !=
                  f"bytes {offset}-{asset.size-1}/{asset.size}"):
                raise SourceError("The Brain download was interrupted. Retry to resume.")
            last = 0.
            with part.open("ab" if offset else "wb") as output:
                async for data in response.aiter_bytes(256 * 1024):
                    offset += len(data)
                    if offset > asset.size:
                        raise SourceError("Unexpected download size.")
                    output.write(data)
                    self.done = completed + offset
                    if time.monotonic() - last > .2:
                        last = time.monotonic()
                        self.notify()
                    await asyncio.sleep(0)
        if offset != asset.size:
            raise SourceError("The download was incomplete. Retry to resume.")
        self.notify()
        if not await self._digest(part, asset.sha):
            part.unlink()
            raise SourceError("The Brain download failed verification. Retry the installation.")
        os.replace(part, dest)

    async def _install(self):
        self.package.mkdir(mode=0o700, exist_ok=True)
        completed = 0
        checked = {}
        for asset in self.assets:
            await self._fetch(asset, completed)
            checked[asset.name] = self._asset_stamp(asset)
            completed += asset.size
        if checked != self.fingerprint():
            raise SourceError("Files changed during setup. Install The Brain again.")
        self.done = completed
        repair_state.write(self.package / "ready.json", checked)
        self.verified = checked

    async def action(self, action):
        if action == "off":
            self.core.settings.set("brain_enabled", False)
            installing = self.installing
            await self.cancel()
            self.note = "Installation paused. Choose Install to resume." if installing else "The Brain is off."
        else:
            self.core.fixing._require_super_deep()
            if action == "install":
                if not self.assets:
                    raise SourceError("The Brain requires 64-bit x86 Linux or Windows.")
                if self.core.fixing._testing_task:
                    raise SourceError("Finish the current game check before installing The Brain.")
                try:
                    await self._run("Installing The Brain…", self._install, installing=True)
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    self.note = "Installation paused. Choose Install to resume."
                    self.notify()
                    return self.status()
                except SourceError:
                    raise
                except Exception as exc:
                    raise SourceError("Installation could not finish. Check your connection and disk space.") from exc
            elif action != "on":
                raise SourceError("Unknown control for The Brain.")
            self.require()
            self.core.settings.set("brain_enabled", True)
            self.note = "The Brain is on."
        self.notify()
        return self.status()

    async def _ask(self, model, endpoint, body):
        async def work():
            self.require()
            stamp = self.fingerprint()
            if self.verified != stamp:
                for asset in self.assets:
                    if not await self._digest(self.package / asset.name, asset.sha):
                        (self.package / "ready.json").unlink(missing_ok=True)
                        raise SourceError("Install The Brain again to replace a damaged file.")
                if self.fingerprint() != stamp:
                    raise SourceError("Files changed during verification. Install The Brain again.")
                self.verified = stamp
            async with asyncio.timeout(50):
                return await brain_runtime.request(self.package, self.assets[0], model, endpoint, body,
                                                   self.start, self.stop)
        return await self._run("The Brain is comparing tests…", work)

    async def rank(self, session, candidates):
        """Only reorder existing validated tests. Keep the normal order on uncertainty or interruption."""
        if (not script_repair.SUPER_DEEP_READY or not self.core.settings.settings.brain_enabled
                or len(candidates) < 2 or self.task or not self.idle()):
            return
        try:
            query = brain_runtime.describe(session.symptom, getattr(session, "focus_ev", None) or session.base_ev)
            focus = getattr(session, "focus", None)
            if focus and focus[0] != "unknown":
                query = " ".join(focus) + " " + query
            if not query:
                return
            if session.report.get("verified_facts"):
                query += " " + " ".join(session.report["verified_facts"][:2])[:200]
            if session.report.get("reviews"):
                query += " Review untested alternatives. Earlier tests did not resolve the failure."
            labels = [" ".join(str(c["label"]).split())[:110] for c in candidates]
            session.step("Investigating", "running", "The Brain · matching symptoms to tests")
            scores = []
            for i in range(0, len(labels), 8):
                if not self.core.settings.settings.brain_enabled or not self.idle():
                    return
                batch = labels[i:i + 8]
                data = await self._ask(MINI, "/v1/embeddings", {"input": [query] + batch})
                scores.extend(brain_runtime.similarity(data, len(batch)))
            order = sorted(range(len(labels)), key=lambda i: -scores[i])
            best, second = order[:2]
            clear = scores[best] >= .36 and scores[best] - scores[second] >= .06
            heavy = not clear or session.blockers or session.report.get("api_gaps") or session.layers
            selected = best if clear else None
            if heavy and self.core.settings.settings.brain_enabled and self.idle():
                session.step("Investigating", "running", "The Brain · comparing repair options")
                shortlist = order[:5]
                missing = sorted(session.blockers)[:4]
                for gap in session.report.get("api_gaps", [])[:4]:
                    if not gap.get("optional"):
                        missing.append(f"{gap['dll']}!{gap['function']}")
                if missing:
                    query += "\nMissing functions " + ", ".join(missing)[:250]
                reply = await self._ask(QWEN, "/completion",
                                        brain_runtime.prompt(query, [labels[i] for i in shortlist]))
                pick = brain_runtime.choice(reply, len(shortlist))
                if pick is None:
                    selected = None
                elif scores[best] - scores[shortlist[pick]] <= .18:
                    # Resolve close calls without displacing a much stronger symptom match.
                    selected = shortlist[pick]
            if not self.core.settings.settings.brain_enabled or not self.idle():
                return
            if selected is not None:
                candidates.insert(0, candidates.pop(selected))
            session.report.setdefault("brain", []).append(dict(selected=selected is not None))
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        except Exception as exc:
            log.warning("The Brain skipped a ranking (%s)", type(exc).__name__)
            session.report["notes"].append("The Brain was unavailable. Continuing with the built-in repair order.")

    async def review_retries(self, session, cases):
        """Compare prior trials with current evidence. Missing or invalid advice stays neutral."""
        if (not cases or not script_repair.SUPER_DEEP_READY or not self.core.settings.settings.brain_enabled
                or self.task or not self.idle()):
            return {}
        try:
            session.step("Investigating", "running", "The Brain · reviewing earlier Deep tests")
            reply = await self._ask(QWEN, "/completion", brain_runtime.retry_prompt(session, list(cases.values())))
            text = reply["content"].strip()
            if (self.core.settings.settings.brain_enabled and self.idle()
                    and len(text) == len(cases) and set(text) <= set("RSX")):
                return dict(zip(cases, text))
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        except Exception as exc:
            log.warning("The Brain skipped a retry review (%s)", type(exc).__name__)
        return {}

    async def reference(self, topic):
        """Confirm a local fact with a separate, short-lived, read-only client."""
        from ezgd.library import repair_research
        settings = self.core.settings.settings
        if (not script_repair.SUPER_DEEP_READY or not settings.brain_enabled or not settings.brain_research
                or topic not in repair_research.REFERENCES or self.task or not self.idle()):
            return
        try:
            result = await self._run("Checking official documentation…", lambda: repair_research.lookup(topic))
            if settings.brain_enabled and settings.brain_research:
                return result
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        except Exception as exc:
            log.debug("Skipped documentation check (%s)", type(exc).__name__)

    async def write_expression(self, site, previous="", problem="", facts=()):
        """Return a proposal only. The caller independently parses and replays the edit."""
        if (not script_repair.SUPER_DEEP_READY or not self.core.settings.settings.brain_enabled
                or not self.core.settings.settings.brain_code_repairs or self.task or not self.idle()):
            return
        try:
            body = site.request(previous, problem, facts)
            reply = await self._ask(QWEN, "/completion", body)
            value = reply["content"].strip()
            if (self.idle() and self.core.settings.settings.brain_enabled
                    and self.core.settings.settings.brain_code_repairs and value and value != "SKIP"):
                return value
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        except Exception as exc:
            log.warning("Skipped code proposal (%s)", type(exc).__name__)
