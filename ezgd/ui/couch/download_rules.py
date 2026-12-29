"""Where a download goes, what is asked before it starts, and when nothing has to be asked. (Rules only.)"""

from __future__ import annotations

from pathlib import Path

from ezgd.core.fsutil import format_bytes, free_space, safe_dirname


def defaults(settings: dict, title: str) -> dict:
    game_dir = str(Path(settings.get("install_dir") or Path.home() / "Games") / safe_dirname(title))
    one = bool(settings.get("downloads_in_game_folder", True))
    auto = bool(settings.get("auto_extract", True))
    return {"dest_dir": game_dir if one else (settings.get("download_dir") or str(Path.home() / "Downloads")),
            "auto_extract": auto, "extract_dest": game_dir if auto else None, "selected_files": None}


def confirm_lines(prep: dict, v: dict) -> tuple[list[tuple[str, str]], str | None]:
    """(what the question lists, what stands in the way or None)."""
    size = prep.get("size")
    try:
        free = free_space(Path(v["dest_dir"]))
    except OSError:
        free = None
    lines = [("File", prep.get("name") or prep.get("title") or ""),
             ("Size", format_bytes(size) if size else "known once it starts"),
             ("How", ("Torrent" if prep.get("kind") == "torrent" else "Direct download") + f" · {prep.get('method')}"),
             ("Saved to", v["dest_dir"]),
             ("Free space", format_bytes(free) if free is not None else "unknown")]
    install = prep.get("install_size") if v["auto_extract"] else None
    if size and install:
        approx = "about " if prep.get("install_size_guessed") else ""
        need = f"{approx}{format_bytes(size + install)} (download + installed game)"
        if free is not None and size <= free < size + install:
            need += " — installing it may run out of space"
        lines.append(("Needs", need))
    if prep.get("password"):
        lines.append(("Password", f"{prep['password']} (entered for you)"))
    lines.append(("Then", "Installed automatically when it finishes" if v["auto_extract"] else
                  "Kept as an archive (install it from the Library)"))
    problem = None
    if free is not None and size and size > free:
        problem = "There is not enough free space for this download."
    return lines, problem


def must_ask(settings: dict, prep: dict, v: dict) -> bool:
    """Something to decide before it starts (as on the desktop, see DownloadOptionsDialog.must_ask): not surely
    enough room, or the usual folder is not there (its drive may not be connected)."""
    base = Path(settings.get("install_dir" if settings.get("downloads_in_game_folder", True) else "download_dir") or "")
    try:
        free = free_space(Path(v["dest_dir"]))
    except OSError:
        return True
    need = (prep.get("size") or 0) + ((prep.get("install_size") or 0) if v["auto_extract"] else 0)
    return need > free or not base.is_absolute() or not base.is_dir()
