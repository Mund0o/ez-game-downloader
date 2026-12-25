"""New versions of the app itself: looking for them, downloading one, and handing over to the restart.

``selfupdate`` does the work on files (releases, signatures, unpacking, the swap); this keeps track of where the
app is with it — what was found, what is downloaded and waits for a restart — and tells the window."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable

from ezgd import __version__
from ezgd.core import selfupdate
from ezgd.core.fsutil import save_json
from ezgd.core.settings import SettingsStore
from ezgd.net.client import SafeHttpClient
from ezgd.platform import IS_WINDOWS
from ezgd.platform.paths import AppPaths
from ezgd.sources.base import SourceError

log = logging.getLogger(__name__)


class AppUpdates:
    EVERY = 24 * 3600                        # GitHub is asked at most once a day (more often only by hand)

    def __init__(self, paths: AppPaths, settings: SettingsStore, client: SafeHttpClient,
                 emit: Callable[[str, Any], None]):
        self.paths = paths
        self.settings = settings
        self.client = client
        self.emit = emit

    def _path(self) -> Path:
        return self.paths.data / "app-update.json"

    def _state(self) -> dict:
        try:
            d = json.loads(self._path().read_text("utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, d: dict) -> None:
        try:
            save_json(self._path(), d)
        except OSError:
            pass

    async def status(self) -> dict:
        st = self._state()
        app = selfupdate.install_dir()
        staged = bool(not IS_WINDOWS and app and selfupdate.staged_version(app) and st.get("staged_version"))
        return {**st, "current": __version__, "repo": self.settings.settings.update_repo or selfupdate.DEFAULT_REPO,
                "packaged": app is not None, "install_dir": str(app) if app else None, "staged": staged,
                "can_install": app is not None and os.name != "nt"}

    async def set_repo(self, text: str) -> str:
        repo = selfupdate.parse_repo(text) if (text or "").strip() else ""
        if repo.lower() == selfupdate.DEFAULT_REPO.lower():
            repo = ""                                   # the official repository is the default; store nothing
        self.settings.set("update_repo", repo)
        return repo or selfupdate.DEFAULT_REPO

    async def check(self, manual: bool = True) -> dict:
        info = await selfupdate.check(self.client, self.settings.settings.update_repo or selfupdate.DEFAULT_REPO)
        st = self._state()
        st.update(last_check=time.time(), latest=info)
        if info["newer"] and st.get("notified") != info["version"]:
            st["notified"] = info["version"]
            self.emit("notify", ("App update available", f"EZ Game Downloader {info['version']} is out (you have "
                                                         f"{info['current']}). Settings installs it.",
                                 {"app_update": True}))
        self._save(st)
        self.emit("app_update", info)
        return info

    async def run(self) -> None:
        """In the background for as long as the app runs: a look once a day, unless that is switched off."""
        await asyncio.sleep(60)
        try:
            await asyncio.to_thread(selfupdate.cleanup_previous, selfupdate.install_dir())
        except Exception:
            log.exception("removing the previous version failed")
        while True:
            s = self.settings.settings
            if s.check_app_updates and \
                    time.time() - self._state().get("last_check", 0) > self.EVERY - 60:
                try:
                    await self.check(manual=False)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.info("app update check failed: %s", exc)
            await asyncio.sleep(3600)

    async def download(self) -> dict:
        """Download, verify (SHA-256) and unpack the latest release next to the app; installing needs a restart."""
        if IS_WINDOWS:
            raise SourceError("Download the Windows EXE from the release page to update this copy.")
        app = selfupdate.install_dir()
        if app is None:
            raise SourceError("This copy runs from source code — update it with git/pip, or use a packaged build.")
        info = await self.check()
        if not info["newer"]:
            raise SourceError(f"You already have the newest version ({info['current']}).")
        last = [0.0]

        def progress(got: int, total: int) -> None:
            now = time.monotonic()
            if now - last[0] > 0.3 or got == total:
                last[0] = now
                self.emit("app_update_progress", {"received": got, "total": total, "status": "downloading"})
        try:
            archive = await selfupdate.download(self.client, info, self.paths.updates, progress)
            self.emit("app_update_progress", {"received": 1, "total": 1, "status": "unpacking"})
            try:
                await asyncio.to_thread(selfupdate.stage, archive, app, info["version"])
            finally:
                archive.unlink(missing_ok=True)
        except selfupdate.UpdateError as exc:
            self.emit("app_update_progress", {"status": "failed", "error": str(exc)})
            raise SourceError(str(exc)) from exc
        st = self._state()
        st["staged_version"] = info["version"]
        self._save(st)
        self.emit("app_update_progress", {"received": 1, "total": 1, "status": "ready"})
        log.info("app update %s downloaded, verified and unpacked", info["version"])
        return info

    async def install(self, argv: list[str]) -> None:
        """Start the swap script; the UI quits the app right after this returns."""
        app = selfupdate.install_dir()
        if app is None:
            raise SourceError("This copy runs from source code.")
        try:
            await asyncio.to_thread(selfupdate.schedule_swap, app, self.paths.data, self.paths.logs,
                                    selfupdate.relaunch_args(argv))
        except selfupdate.UpdateError as exc:
            raise SourceError(str(exc)) from exc
        st = self._state()
        st.pop("staged_version", None)
        self._save(st)
