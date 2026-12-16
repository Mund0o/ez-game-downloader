"""Shared decisions for interactive tests and automatic repair."""
from __future__ import annotations


def passed(run: dict) -> bool:
    """Positive startup evidence only. A live process may still have a frozen window."""
    return (run.get("outcome") == "ran" and not run.get("stuck") and not run.get("rejected")
            and run.get("picture") not in ("black", "frozen")
            and ("probe" not in run or (run.get("probe") or {}).get("ok") is True))


def candidate(run: dict) -> bool:
    return bool(run.get("overrides")) and passed(run)


def snapshot(edits: list[dict]) -> dict:
    """Keep small config originals in memory until undo. Disk backups remain available separately."""
    from pathlib import Path
    files = {}
    for edit in edits:
        path = Path(edit["path"])
        if (edit.get("kind") == "move_aside" or path in files or path.is_symlink()
                or (path.exists() and (not path.is_file() or path.stat().st_size > 4 * 1024 * 1024))):
            continue
        files[path] = path.read_bytes() if path.exists() else None
    return files


def track(journal: dict, originals: dict) -> None:
    for path, original in originals.items():
        if path.is_file() and not path.is_symlink():
            data = path.read_bytes()
            if data != original:
                previous = journal.get(path)
                first = previous[0] if previous and previous[1] == original else original
                journal[path] = first, data


def restore(journal: dict) -> list[str]:
    """Never overwrite a later player edit or a replaced link."""
    skipped = []
    for path, (original, expected) in journal.items():
        try:
            if path.is_symlink() or path.read_bytes() != expected:
                skipped.append(path.name)
            elif original is None:
                path.unlink()
            else:
                path.write_bytes(original)
        except OSError:
            skipped.append(path.name)
    return skipped
