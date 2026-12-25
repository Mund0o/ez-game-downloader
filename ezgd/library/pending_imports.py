"""Finished in-app browser downloads that are not in the Library yet.

The browser's downloads live in memory only. An app that closed between "download finished" and "in the Library" (a big
file is checked first, which takes minutes) forgot the file: a complete 67.7 GB game stayed on the disk unseen and was
downloaded again (EZGD-SEGV-29A1AB, 2026-12-24). Each finished file is noted here first and crossed out once it has been
dealt with; the next start takes up what is left (AppCore.resume_browser_imports)."""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

from ezgd.core.safefiles import write_file

log = logging.getLogger(__name__)


class PendingImports:
    """Used by the interface (a download finished) and the core (it is in the Library): every call holds the lock."""

    TRIES = 3                          # starts that take a file up; then it is left to "Import downloaded file…"

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._rows: dict[str, dict] = {}
        try:
            data = json.loads(self.path.read_text("utf-8"))
            for r in data if isinstance(data, list) else []:
                if isinstance(r, dict) and isinstance(r.get("path"), str) and isinstance(r.get("game_id"), str):
                    entry, at, tries = r.get("entry_id"), r.get("at"), r.get("tries")
                    self._rows[r["path"]] = {
                        "path": r["path"], "game_id": r["game_id"], "entry_id": entry if isinstance(entry, int) else None,
                        "at": float(at) if isinstance(at, (int, float)) else 0.0,
                        "tries": tries if isinstance(tries, int) else 0}
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            log.warning("the list of downloads still to import could not be read: %s", exc)

    def _save(self) -> None:
        try:
            write_file(self.path.parent, self.path.name, json.dumps(list(self._rows.values())).encode())
        except OSError as exc:                       # a full disk must not stop the import itself
            log.warning("the list of downloads still to import could not be saved: %s", exc)

    def add(self, path: Path | str, game_id: str, entry_id: int | None = None) -> None:
        with self._lock:
            self._rows[str(path)] = {"path": str(path), "game_id": game_id, "entry_id": entry_id, "at": time.time(),
                                     "tries": 0}
            self._save()

    def done(self, path: Path | str) -> None:
        with self._lock:
            if self._rows.pop(str(path), None) is not None:
                self._save()

    def tried(self, path: Path | str) -> int:
        """Counted before each try, so a file that brings the app down is not taken up forever."""
        with self._lock:
            r = self._rows.get(str(path))
            if r is None:
                return 0
            r["tries"] += 1
            self._save()
            return r["tries"]

    def rows(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._rows.values()]
