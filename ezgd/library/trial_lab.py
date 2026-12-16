"""Private, disposable game trees for Super Deep. File isolation, not a security boundary."""
from __future__ import annotations

import copy
import hashlib
import os
import re
import shutil
import stat
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from ezgd.installation import archives
from ezgd.library import game_files, minidump, repairs, script_repair

MAX_FILES = 250_000
REFERENCE_LIMIT = 512 * 1024 * 1024


def check_cancel(cancel):
    if cancel and cancel.is_set():
        raise InterruptedError("Stopped copying the test installation.")


def digest(path, cancel=None):
    h = hashlib.sha256()
    with path.open("rb") as src:
        while data := src.read(1024 * 1024):
            check_cancel(cancel)
            h.update(data)
    return h.hexdigest()


def root_of(entry):
    root = Path(entry.install_path or "")
    exe = Path(entry.executable or "")
    if (not root.is_absolute() or root == root.parent or root.is_symlink() or exe.is_symlink() or not exe.is_file()
            or not exe.is_relative_to(root) or not exe.resolve().is_relative_to(root.resolve())
            or ".." in exe.parts or ".." in root.parts):
        raise ValueError("Choose an executable inside the game folder first.")
    return root


def _clone(src, dst, cancel):
    # Copy-on-write where available, never hardlink an original into the test.
    with src.open("rb") as source, dst.open("xb") as target:
        try:
            import fcntl
            fcntl.ioctl(target, 0x40049409, source.fileno())  # Linux FICLONE
        except (ImportError, OSError):
            if src.stat().st_size + 256 * 1024 * 1024 > shutil.disk_usage(dst.parent).free:
                raise ValueError("Not enough space for an isolated installation.")
            while data := source.read(1024 * 1024):
                check_cancel(cancel)
                target.write(data)
    shutil.copystat(src, dst, follow_symlinks=False)
    dst.chmod(dst.stat().st_mode & 0o777)


def plugins(entry):
    base = Path(entry.executable).parent
    root = root_of(entry)
    result = []
    for folder in ("BepInEx/plugins", "Mods", "plugins", "www/js/plugins"):
        directory = game_files.local_path(base, folder)
        if not directory or not directory.is_dir():
            continue
        for item in sorted(directory.iterdir()):
            if (not item.is_symlink() and not item.name.startswith(".")
                    and (item.is_dir() or item.suffix.lower() in {".dll", ".js", ".lua", ".pak"})):
                result.append(item.relative_to(root).as_posix())
    return result


@contextmanager
def installation(entry, scratch, cancel=None, *, disabled=(), patches=()):
    root = root_of(entry)
    if scratch.resolve().is_relative_to(root.resolve()):
        raise ValueError("The trial directory must be outside the game.")
    if disabled and not set(disabled) <= set(plugins(entry)):
        raise ValueError("The plugin list changed.")
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch, prefix="trial-") as tmp:
        dest = Path(tmp) / "game"
        dest.mkdir()
        count = 0

        def visit(src, out):
            nonlocal count
            for p in src.iterdir():
                check_cancel(cancel)
                count += 1
                if count > MAX_FILES or len(p.relative_to(root).parts) > 80:
                    raise ValueError("Installation exceeds the test copy limit.")
                if p.relative_to(root).as_posix() in disabled:
                    continue
                mode = p.lstat().st_mode
                target = out / p.name
                if stat.S_ISDIR(mode):
                    target.mkdir()
                    visit(p, target)
                elif stat.S_ISREG(mode):
                    _clone(p, target, cancel)
                else:
                    raise ValueError("Cannot isolate an installation containing links or special files.")

        visit(root, dest)
        trial = copy.copy(entry)
        trial.install_path = str(dest)
        trial.executable = str(dest / Path(entry.executable).relative_to(root))
        for patch in patches:
            script_repair._replace(trial, patch.name, patch.before, patch.after)
        check_cancel(cancel)
        yield trial


def references(entry, records, password, tool, cancel, scratch, stage=None, staged=None):
    """Hash-match immutable assets and collect factory settings. Last archive wins.
    A difference may be intentional, so never restore arbitrary archive files to the live tree.
    """
    root = root_of(entry).resolve()
    items, notes = {}, []
    payloads = {}
    for record in records:
        path, dest = Path(record["archive"]), Path(record["dest"]).resolve()
        if path.is_symlink() or not path.is_file():
            notes.append("Archive unavailable")
            continue
        try:
            fmt = archives.detect_format(path)
            if not fmt:
                continue
            for member in archives.list_members(path, fmt, password, tool):
                check_cancel(cancel)
                if member.is_dir or member.is_link or member.is_special:
                    continue
                rel = archives._norm(member.name)
                file = archives.safe_member_path(dest, rel)
                if file.is_relative_to(root) and file.suffix.lower() in {
                    ".exe", ".dll", ".pak", ".assets", ".bundle", ".png", ".ogg", ".ini", ".cfg", ".json"
                }:
                    items[file] = (path, rel, member.size)
        except archives.ArchiveError:
            notes.append("Could not read archive index")
    remaining = REFERENCE_LIMIT
    changes = {}
    verified = set()
    origins = {}
    checked = 0
    scratch.mkdir(parents=True, exist_ok=True)
    # Give the selected executable and settings priority over large asset packs.
    exe = Path(entry.executable).resolve()
    ordered = sorted(items, key=lambda f: (f != exe, f.name.lower() not in script_repair.CONFIGS))
    grouped = {}
    for file in ordered:
        grouped.setdefault(items[file][0], []).append(file)
    for path, files in grouped.items():
        group = {}
        for file in files:
            _, rel, size = items[file]
            if (file.is_symlink() or (file.exists() and not file.is_file())
                    or not file.resolve().is_relative_to(root)):
                continue
            actual = file.stat().st_size if file.is_file() else 0
            if not size or size < 0 or max(size, actual) > remaining:
                notes.append("Skipped oversized or unknown-size files")
                continue
            remaining -= max(size, actual)
            group[rel] = (file, size)
        if not group:
            continue
        with tempfile.TemporaryDirectory(dir=scratch) as tmp:
            try:
                archives.extract(path, Path(tmp), only=set(group), password=password, rar_tool=tool,
                                 progress=lambda *args: check_cancel(cancel))
                for rel, (file, size) in group.items():
                    source = archives.safe_member_path(Path(tmp), rel)
                    check_cancel(cancel)
                    if source.is_symlink() or not source.is_file() or source.stat().st_size != size:
                        continue
                    original = digest(file, cancel) if file.is_file() else None
                    checked += 1
                    archived = digest(source, cancel)
                    if archived == original:
                        if file == exe:
                            verified.add(path)
                    else:
                        name = file.relative_to(root).as_posix()
                        origins[name] = path
                        if (stage and file.suffix.lower() in {".pak", ".assets", ".bundle", ".png", ".ogg"}
                                and not any(part.startswith(".") or part.lower() in
                                            {"mods", "plugins", "saves", "saved", "userdata", "workshop"}
                                            for part in Path(name).parts)
                                and not file.with_name(file.name + ".old").exists()):
                            cached = stage / str(len(payloads))
                            shutil.copyfile(source, cached)
                            payloads[name] = cached, archived
                        changes[name] = (original, source.read_bytes() if size <= 1024 * 1024 and
                                         file.suffix.lower() in {".ini", ".cfg", ".json"} else None)
            except archives.ArchiveError:
                notes.append("Could not verify archive contents")
    for name, (sha, payload) in changes.items():
        if payload and origins[name] not in verified:
            notes.append("No matching archived executable for factory preferences")
            changes[name] = (sha, None)
    if staged is not None:
        staged.update({name: item for name, item in payloads.items() if origins[name] in verified})
    return checked, changes, sorted(set(notes))


def menu(run):
    return repairs.passed(run) and run.get("picture") == "menu"


async def minimize(parts, passes):
    """Try dropping groups, then individual changes. Keep interacting causes together."""
    kept = list(parts)
    width = max(1, len(kept) // 2)
    while width:
        start = 0
        while start < len(kept) and len(kept) > 1:
            smaller = kept[:start] + kept[start + width:]
            if smaller and await passes(smaller):
                kept = smaller
            else:
                start += width
        width //= 2
    return kept


def version(name):
    match = re.fullmatch(r"Proton (\d+)\.(\d+)(?:-(\d+))?", name)
    if match:
        return tuple(int(x or 0) for x in match.groups())


def regression(rows):
    """A boundary between tested versions, never infer the status of missing builds."""
    ordered = []
    for name, run in rows:
        number = version(name)
        if number and run.get("comparable", True) and (menu(run) or run["outcome"] == "crashed"):
            ordered.append((number, name, menu(run)))
    ordered.sort()
    return [(a[1], b[1]) for a, b in zip(ordered, ordered[1:]) if a[2] and not b[2]]


_EVENTS = (("API unavailable", r"unimplemented function"), ("Missing dependency", r"import_dll.*not found"),
           ("Graphics device lost", r"device_(?:lost|removed|hung)"), ("Memory exhausted", r"out of (?:video )?memory"),
           ("Script failure", r"traceback|script error|uncaught typeerror"),
           ("Exception", r"unhandled exception|access violation|fatal error"),
           ("Menu", r"main menu (?:shown|loaded)"))
_CLOCK = re.compile(r"(?<!\d)((?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d)(?:[.,](\d{1,6}))?")


def timeline(evidence, dumps=()):
    """Only correlate clocked events by time. Leave undated evidence explicitly unordered."""
    rows = []
    for key, source in (("text", "Wine"), ("extra", "Engine"), ("graphics", "Graphics")):
        for line in (evidence.get(key) or "")[-128000:].splitlines():
            event = next((title for title, pattern in _EVENTS if re.search(pattern, line, re.I)), None)
            if event:
                match = _CLOCK.search(line)
                clock = match[1] + "." + (match[2] or "").ljust(6, "0") if match else None
                rows.append((clock, source, event))
    for dump in dumps:
        if dump and dump.code is not None:
            module = dump.module.name if dump.module else "unknown"
            rows.append((datetime.fromtimestamp(dump.mtime).strftime("%H:%M:%S.%f"), "Dump",
                         f"{Path(module).name} · 0x{dump.code:08x}"))
    # Trial windows are shorter than a day. A jump across midnight belongs to the next day.
    times = [clock for clock, _, _ in rows if clock]
    rollover = times and int(max(times)[:2]) - int(min(times)[:2]) > 12

    def order(row):
        clock = row[0]
        return (2, "") if clock is None else (int(bool(rollover) and clock < "12"), clock)

    return sorted(rows, key=order)[-64:]


def dumps(entry, prefix, since):
    return [minidump.read_minidump(p) for p in minidump.find_dumps(
        Path(entry.executable).parent, prefix, since)[:4] if not p.is_symlink() and p.stat().st_mtime >= since]
