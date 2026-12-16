"""Small, game-specific controller timeline. Never copy game output, Steam logs or input events."""

import json
import os
import threading
import time
from pathlib import Path

from ezgd.platform import gamepads, steam, steaminput

# Both recording and reading restrict the vocabulary so even a damaged log can be shared safely.
EVENTS = {
    "direct": "Direct launch", "steam": "Steam launch", "exit": "Game ended",
    "deferred": "Waiting for Steam", "disabled": "Layout management disabled",
    "request": "Requested layout", "silent": "No reply from Steam", "rejected": "Steam chose another layout",
    "accepted": "Steam activated layout", "no_pad": "Layout produced no gamepad",
    "lost": "Virtual gamepad disappeared", "present": "Virtual gamepad detected",
    "changed": "Controller devices changed", "retry": "Automatic reconnect requested",
    "manual": "Manual reconnect requested", "missing": "No matching shortcut",
    "mapped_off": "Steam disabled the gamepad after sign-in", "waiting": "Waiting for a virtual gamepad",
    "offline": "Steam unavailable", "held": "Quick menu kept the layout",
    "native": "Game manages its own input", "blocked": "Proton option may block Steam Input",
    "check": "Pre-launch check", "timeout": "Gamepad not ready at launch", "ready": "Gamepad ready at launch",
    "fallback": "Using a different shortcut", "paused": "Recovery paused",
}
FIELDS = {"layout", "pads", "valve", "devices", "unreadable", "steam", "enabled", "delay", "opt_in",
          "shortcut", "profile", "conflicts", "own", "overlay", "through_steam"}
LIMIT = 128
_LOCK = threading.Lock()


def devices() -> dict:
    """Only hardware type IDs, never device names, serials or event paths."""
    info = [] if os.environ.get("EZGD_NO_GAMEPADS") == "1" else gamepads.gamepad_info()
    return {"devices": sorted((v << 16) | p for _, _, v, p, _ in info),
            "unreadable": sum(not os.access(path, os.R_OK) for path, *_ in info),
            "valve": sorted(steam.valve_controllers()), "pads": len(steaminput.virtual_pads())}


def _clean(data):
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if k in FIELDS and
            (isinstance(v, (int, bool)) or (isinstance(v, list) and len(v) <= 64
                                           and all(type(x) is int for x in v)))}


class Timeline:
    def __init__(self, directory: Path):
        self.directory = directory

    def _file(self, eid: int) -> Path:
        return self.directory / f"controller-{int(eid)}.jsonl"

    def record(self, eid: int, event: str, **data) -> None:
        if event not in EVENTS:
            return
        try:
            path = self._file(eid)
            line = json.dumps([int(time.time() * 1000), event, _clean(data)]) + "\n"
            with _LOCK:
                if path.exists() and path.stat().st_size >= 32768:
                    path.replace(path.with_suffix(".previous"))
                with path.open("a", encoding="utf-8") as out:
                    out.write(line)
        except (OSError, ValueError):
            pass  # diagnostics must never block play

    def recent(self, eid: int) -> list:
        path = self._file(eid)
        rows = []
        with _LOCK:
            for source in (path.with_suffix(".previous"), path):
                try:
                    with source.open("rb") as f:
                        f.seek(max(0, f.seek(0, 2) - 65536))
                        lines = f.read(65536).splitlines()
                except OSError:
                    continue
                for line in lines[-LIMIT:]:
                    try:
                        stamp, event, data = json.loads(line)
                        if type(stamp) is int and 0 < stamp < 4102444800000 and event in EVENTS:
                            rows.append((stamp, event, _clean(data)))
                    except (ValueError, TypeError, RecursionError):
                        continue
        return rows[-LIMIT:]
