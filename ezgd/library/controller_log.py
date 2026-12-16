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
    "shortcut": "Steam shortcut detected", "lost_layout": "Steam returned to desktop",
    "stuck": "Guide button layout stuck", "send_error": "Could not send Steam layout request",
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


def guidance(state: dict) -> str:
    if state["profile"] == "native":
        return "Native input selected. The app leaves Steam's layout alone for this game."
    if not state["enabled"]:
        return "Automatic layouts are off. Enable controller layouts in Settings to use Steam Input recovery."
    if state["unreadable"]:
        return "Linux detected a controller the app cannot read. Check device permissions and reconnect it."
    if not state["steam"]:
        return "Steam is offline. Start it if your controller needs Steam Input."
    if state["preferred"] and state["preferred"] not in dict(state["options"]):
        return "The chosen shortcut is missing. Select another layout before your next launch."
    if state["pads"]:
        return "A Steam gamepad exists. Check in-game input. Some games only see pads connected at startup."
    if not state["own"] and not state["preferred"]:
        return "No matching shortcut. Use Add to Steam in the game menu and choose the Gamepad template in Steam."
    if state["delay"] is not None:
        return f"No virtual pad yet. Checking again in about {state['delay']} seconds."
    return "No virtual pad now. Steam can create one at launch. Native gamepads may work without one."


def _value(key, value):
    if value is None:
        return "unknown"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if key == "devices":
        return ", ".join(f"{x >> 16:04x}:{x & 65535:04x}" for x in value) if isinstance(value, list) and value else "none"
    if key == "valve":
        return ", ".join(f"28de:{x:04x}" for x in value) if isinstance(value, list) and value else "none"
    return str(value)


def report(state: dict) -> str:
    from datetime import datetime, timezone
    from ezgd import __version__

    lines = [f"EZ Game Downloader {__version__} | Linux controller report v1", guidance(state), "",
             "Current state (device IDs are vendor:product, virtual pads are system-wide)"]
    labels = {"running": "Game running", "profile": "Controller profile", "preferred": "Layout preferred",
              "steam": "Steam running", "enabled": "Layout management enabled", "overlay": "App overlay enabled",
              "through_steam": "Launch via Steam enabled", "devices": "Gamepad IDs", "unreadable": "Unreadable nodes",
              "valve": "Valve hardware", "pads": "Steam virtual gamepads", "own": "Matching shortcuts",
              "fallback": "Other shortcuts", "opt_in": "Steam Input opt-in mask", "layout": "Forced layout",
              "delay": "Next retry in seconds"}
    for key, label in labels.items():
        lines.append(f"{label} = {_value(key, state.get(key))}")
    lines += ["", "Recent events for this game (UTC, oldest first)"]
    if not state["events"]:
        lines.append("No events yet. Start the game and reproduce the issue, then save a new report.")
    for stamp, event, data in state["events"]:
        when = datetime.fromtimestamp(stamp / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        detail = "  ".join(f"{k}={_value(k, v)}" for k, v in data.items())
        lines.append(f"{when}  {EVENTS[event]}  {detail}".rstrip())
    return "\n".join(lines)


def save_report(folder: Path, text: str) -> Path:
    """A new private text file on each click, even if two saves occur within one second."""
    import tempfile

    folder.mkdir(parents=True, exist_ok=True)
    prefix = time.strftime("EZGD-controller-%Y%m%d-%H%M%S-")
    with tempfile.NamedTemporaryFile(dir=folder, prefix=prefix, suffix=".txt", mode="w", encoding="utf-8",
                                     delete=False) as f:
        f.write(text)
    return Path(f.name)


def game_diagnosis(state: dict) -> list[str]:
    """Summarise only the most recent game session, separately from live device status."""
    events = [event for _, event, _ in state["events"]]
    start = next((i for i in reversed(range(len(events))) if events[i] in ("direct", "steam")), None)
    notes = [guidance(state)]
    if start is None:
        return notes
    session = events[start:]
    if "exit" in session:
        session = session[:session.index("exit")]
    transitions = [ev for ev in session if ev in ("ready", "timeout", "lost", "present", "lost_layout",
                                                   "mapped_off", "no_pad", "retry", "accepted", "rejected")]
    if transitions:
        notes.append("Last launch — " + " → ".join(EVENTS[ev] for ev in transitions[-6:]))
    if any(ev in session for ev in ("lost", "lost_layout", "timeout", "no_pad", "mapped_off")):
        notes.append("Steam Input was interrupted. Try Reconnect and check movement in the game after reconnecting.")
    notes.append("Opening a controller device only confirms detection. Check the buttons in the game.")
    return notes
