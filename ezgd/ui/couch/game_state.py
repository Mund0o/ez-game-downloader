"""What a game in the library is up to and what it still needs before Play. (Rules only: no window, no drawing.)"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

STATUS_TEXT = {"downloaded": "Not installed yet", "extracting": "Installing", "extracted": "Needs setup",
               "installed": "Ready to play", "broken": "Files missing"}

# what the next button does (game_setup.py knows how)
UNPACK, RUN_INSTALLER, INSTALL_IN_STEAM, CHOOSE_PROGRAM, FIND_PROGRAM, PLAY = \
    "unpack", "run_installer", "install_in_steam", "choose_program", "find_program", "play"


def is_ready(e) -> bool:
    return e.status.value == "installed" and bool(e.executable) and \
        (e.setup or {}).get("state") not in ("pending", "installing", "waiting_steam")


def state_text(e, running, suspended, extraction: dict) -> str:
    """A game's state in two or three words. ``extraction``: how far (0–1) the games being unpacked are."""
    if e.id in suspended:
        return "Suspended"
    if e.id in running:
        return "Playing now"
    if e.status.value == "extracting" or e.id in extraction:
        return f"Installing {int(extraction.get(e.id, 0) * 100)}%"
    st = (e.setup or {}).get("state")
    if st == "pending":
        return "Needs installing"
    if st == "installing":
        return "Installer running"
    if st == "waiting_steam":
        return "Waiting for Steam"
    if st == "waiting_parts" and e.status.value == "downloaded":
        return "Waiting for its other parts"
    if e.status.value == "installed" and not e.executable:
        return "Needs setup"
    return STATUS_TEXT.get(e.status.value, e.status.value)


def explanation(state: str) -> str:
    """Why a game in this state (state_text) cannot be played yet."""
    if state.startswith("Installing"):
        return "The game is being unpacked. It can be played as soon as that has finished."
    if state == "Installer running":
        return ("The repack's installer is open in its own window. Finish it there; the game is set up for Play when "
                "it closes.")
    if state == "Files missing":
        return ("The game's files were not found on disk. Fix it from Manage (choose the game file), or uninstall it "
                "and download it again.")
    return "Open Manage to set it up."


@dataclass(frozen=True)
class Step:
    """One line of the checklist from a download to Play."""
    name: str
    state: str                       # done | now | working | todo | problem
    note: str


def steps_to_play(e, extraction: dict) -> tuple[list[Step], tuple[str, str] | None]:
    """(every step, (the next button's words, what it does) or None: nothing to do but wait)."""
    st = (e.setup or {}).get("state")
    status = e.status.value
    out = [Step("Download", "done", "The game's files are on your computer")]
    nxt = None
    if status == "extracting" or e.id in extraction:
        pct = int(extraction.get(e.id, 0) * 100)
        out.append(Step("Unpack", "working", f"{pct} % — this takes a few minutes for a big game"))
    elif status == "downloaded" and st == "waiting_parts":
        out[0] = Step("Download", "working", (e.setup.get("text") or "Some parts are missing").capitalize())
        out.append(Step("Unpack", "todo", "Starts by itself when every part is in"))
    elif status == "downloaded":
        out.append(Step("Unpack", "now", "The downloaded archive goes into your games folder"))
        nxt = ("Unpack the game", UNPACK)
    else:
        out.append(Step("Unpack", "done", e.install_path or "In your games folder"))
    if st == "installing":
        out.append(Step("Run the game's installer", "working", "The installer is open — finish it there"))
    elif st == "pending":
        out.append(Step("Run the game's installer", "now" if nxt is None else "todo",
                        "This repack installs itself (you choose the options)"))
        nxt = nxt or ("Run the installer", RUN_INSTALLER)
    elif st == "installed":
        out.append(Step("Run the game's installer", "done", "Installed"))
    if st == "waiting_steam":
        out.append(Step("Install the base game in Steam", "now" if nxt is None else "todo",
                        f"“{(e.setup or {}).get('base') or 'The base game'}” is free in Steam — the fix goes into it"))
        nxt = nxt or ("Install it in Steam", INSTALL_IN_STEAM)
    if status == "broken":
        out.append(Step("The game's files", "problem", "Not found on disk — choose the game's program again, or "
                                                       "uninstall and download it again"))
        nxt = nxt or ("Choose the game's program", CHOOSE_PROGRAM)
    elif e.executable and status == "installed":
        out.append(Step("Choose the game's program", "done", Path(e.executable).name))
    else:
        busy = any(s.state in ("working", "now") for s in out)
        out.append(Step("Choose the game's program", "todo" if busy else "now",
                        "Which program Play starts — the app picks it when one clearly stands out"))
        if not busy:
            nxt = nxt or ("Choose the game's program", FIND_PROGRAM)
    ready = is_ready(e)
    out.append(Step("Play", "now" if ready else "todo", "Ready!" if ready else "After the steps above"))
    if ready:
        nxt = ("▶  Play", PLAY)
    return out, nxt
