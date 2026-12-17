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
REFERENCE_BATCH = 512 * 1024 * 1024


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
def installation(entry, scratch, cancel=None, *, disabled=(), patches=(), reject_name=None):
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
                if reject_name and reject_name(p.name):
                    raise ValueError("This installation is ineligible for generated edits.")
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
                if file.suffix.lower() in {".sav", ".save", ".rpgsave", ".rvdata2", ".ess", ".slot"}:
                    continue
                if file.is_relative_to(root) and not any(
                        part.lower() in {"saves", "saved", "userdata", "workshop", "mods", "plugins"}
                        for part in file.relative_to(root).parts):
                    items[file] = (path, rel, member.size)
        except archives.ArchiveError:
            notes.append("Could not read archive index")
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
    def batches():
        for path, files in grouped.items():
            group = {}
            total = 0
            for file in files:
                check_cancel(cancel)
                _, rel, size = items[file]
                if (file.is_symlink() or (file.exists() and not file.is_file())
                        or not file.resolve().is_relative_to(root)):
                    continue
                if not size or size < 0:
                    notes.append("Skipped empty or unknown-size archive members")
                    continue
                if group and (total + size > REFERENCE_BATCH or len(group) >= 4096):
                    yield path, group, total
                    group, total = {}, 0
                group[rel] = (file, size)
                total += size
            if group:
                yield path, group, total

    for path, group, total in batches():
        if total + 256 * 1024 * 1024 > shutil.disk_usage(scratch).free:
            notes.append("Insufficient space to verify some archive members")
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
                            if source.stat().st_dev == stage.stat().st_dev:
                                source.rename(cached)
                            else:
                                _clone(source, cached, cancel)
                            payloads[name] = cached, archived
                        changes[name] = (original, source.read_bytes() if size <= 1024 * 1024 and
                                         file.suffix.lower() in {".ini", ".cfg", ".json"} else None)
            except (archives.ArchiveError, OSError):
                check_cancel(cancel)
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


async def minimize(parts, passes, *, exhausted=None):
    """Try dropping groups, then individual changes. Keep interacting causes together."""
    kept = list(parts)
    width = max(1, len(kept) // 2)
    while width:
        start = 0
        while start < len(kept) and len(kept) > 1:
            if exhausted and exhausted():
                return kept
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
    match = re.fullmatch(r"(?:GE-Proton|EZ-Proton-)(\d+)-(\d+)(?:-r(\d+))?(?:-x86_64)?", name)
    if match:
        return tuple(int(x or 0) for x in match.groups())


def family(name):
    return name.split("-", 1)[0] if "-" in name and not name.startswith("Proton ") else "Valve"


def regression(rows):
    """A boundary between tested versions, never infer the status of missing builds."""
    ordered = []
    for name, run in rows:
        number = version(name)
        if number and run.get("comparable", True) and (menu(run) or run["outcome"] == "crashed"):
            ordered.append((family(name), number, name, menu(run)))
    # Contradictory repeats are inconclusive. Never bisect unrelated release lines.
    samples = {}
    for line, number, name, ok in ordered:
        samples.setdefault((line, number, name), set()).add(ok)
    tested = sorted((*key, next(iter(flags))) for key, flags in samples.items() if len(flags) == 1)
    return [(a[2], b[2]) for a, b in zip(tested, tested[1:])
            if a[0] == b[0] and a[1] < b[1] and a[3] and not b[3]]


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


def faults(dumps):
    """Module-relative offsets remain comparable across address randomization."""
    return [dict(code=f"0x{dump.code:08x}", thread=dump.thread_id,
                 module=Path(dump.module.name.replace("\\", "/")).name[:100] if dump.module else "unknown",
                 offset=hex(dump.offset) if dump.offset is not None else None,
                 access={0: "read", 1: "write", 8: "execute"}.get(dump.access))
            for dump in dumps if dump and dump.code is not None]


def dumps(entry, prefix, since):
    return [minidump.read_minidump(p) for p in minidump.find_dumps(
        Path(entry.executable).parent, prefix, since)[:4] if not p.is_symlink() and p.stat().st_mtime >= since]


def failures(evidence):
    """Stable error lines, ignoring prefixes, clocks, process IDs and temporary clone paths."""
    keys = set()
    for name in ("text", "extra", "graphics"):
        for line in (evidence.get(name) or "")[-96000:].splitlines():
            if not re.search(r"(?i)error|fail|cannot|exception|crash|missing|unimplemented|not found|"
                             r"device_(?:lost|hung|removed)|fatal|:err:|invalid|denied|traceback|corrupt", line):
                continue
            line = _CLOCK.sub("", line.lower())
            line = re.sub(r"\b(?:pid|tid)[ :=#]+\d+|\b0x[a-f0-9]{6,16}\b|"
                          r"\b[0-9a-f]{8,16}\b|trial-[\w-]+/game/|^(?:\s*[a-f0-9]{4}:)+", "", line)
            keys.add(" ".join(line.split())[:256])
    return frozenset(keys)


def advanced_past(old, new):
    prior, current = failures(old), failures(new)
    return bool(prior - current and current - prior)


def filesystem(entry, cancel, mount_table=Path("/proc/self/mountinfo")):
    """Read mount flags and identify ambiguous paths without writing to the game directory."""
    root = root_of(entry)
    notes = []
    try:
        mounts = []
        for line in mount_table.read_text().splitlines():
            left, right = line.split(" - ", 1)
            fields = left.split()
            path = Path(fields[4].replace(r"\040", " "))
            if root.resolve().is_relative_to(path):
                mounts.append((len(path.parts), right.split()[0], fields[5].split(",")))
        if mounts:
            _, kind, flags = max(mounts)
            if "ro" in flags:
                notes.append("Read-only game drive. Move the installation before applying file repairs.")
            if "noexec" in flags:
                notes.append("Execution disabled on this drive. Native launchers may fail here.")
            if kind in {"exfat", "vfat", "ntfs", "ntfs3", "fuseblk"}:
                notes.append(f"Check case sensitivity and link support on the {kind} drive. Keep Proton data on Linux storage.")
    except (ValueError, IndexError, OSError):
        pass
    count = 0
    for parent, dirs, files in os.walk(root, followlinks=False):
        check_cancel(cancel)
        count += len(dirs) + len(files)
        if count > MAX_FILES or len(notes) >= 10:
            break
        seen = {}
        for name in dirs + files:
            if name.casefold() in seen:
                notes.append(f"Ambiguous letter case · {seen[name.casefold()]} and {name}")
            seen[name.casefold()] = name
            if len(notes) >= 10:
                break
        if not os.access(parent, os.R_OK | os.X_OK):
            notes.append("Cannot read a game folder · " + Path(parent).name)
    return notes


def dependencies(entry, mods):
    """Read declarative add-on manifests. Never import add-on code or edit load order."""
    import json
    root = root_of(entry)
    manifests, notes, suspects = {}, [], []
    def version_tuple(text):
        if re.fullmatch(r"\d{1,6}(?:\.\d{1,6}){0,3}", str(text)):
            return tuple((list(map(int, str(text).split("."))) + [0] * 4)[:4])
    for name in mods[:512]:
        file = game_files.local_path(root, name + "/manifest.json")
        try:
            if not file or not file.is_file() or file.stat().st_size > 131072:
                continue
            info = json.loads(file.read_text("utf-8-sig"))
            if not isinstance(info, dict):
                continue
            key = info.get("UniqueID") or info.get("id")
            if not isinstance(key, str) or not re.fullmatch(r"[\w.-]{1,128}", key):
                continue
            key = key.lower()
            if key in manifests:
                notes.append("Duplicate add-on ID · " + key)
                suspects.extend([name, manifests[key][0]])
            manifests[key] = (name, info)
        except (ValueError, RecursionError, OSError):
            continue
    edges = {}
    for key, (name, info) in manifests.items():
        edges[key] = set()
        for field in ("loadAfter", "loadBefore", "conflicts"):
            targets = info.get(field)
            if not isinstance(targets, list):
                continue
            for target in targets[:64]:
                if not isinstance(target, str) or target.lower() not in manifests or target.lower() == key:
                    continue
                other = target.lower()
                peer = manifests[other][0]
                if field == "conflicts":
                    notes.append(f"Declared add-on conflict · {key} and {other}")
                    suspects.extend([name, peer])
                    continue
                first, last = (other, key) if field == "loadAfter" else (key, other)
                order = manifests[first][1].get("loadOrder")
                later = manifests[last][1].get("loadOrder")
                if type(order) is int and type(later) is int and order >= later:
                    suspects.extend([name, peer])
                    notes.append(f"Load {first} before {last}")
        deps = info.get("Dependencies", info.get("dependencies", []))
        if not isinstance(deps, list):
            continue
        for dep in deps[:64]:
            if isinstance(dep, str):
                dep = {"id": dep}
            if not isinstance(dep, dict) or dep.get("IsRequired") is False:
                continue
            other = dep.get("UniqueID", dep.get("id"))
            if not isinstance(other, str) or not re.fullmatch(r"[\w.-]{1,128}", other):
                continue
            other = other.lower()
            if other not in manifests:
                suspects.append(name)
                notes.append(f"{key} requires {other} · dependency not found")
                continue
            edges[key].add(other)
            provider = manifests[other][1]
            need = version_tuple(dep.get("MinimumVersion", dep.get("minVersion")))
            actual = version_tuple(provider.get("Version", provider.get("version")))
            if need and actual and actual < need:
                notes.append(f"{key} requires a newer version of {other}")
                suspects.append(name)
            order, earlier = info.get("loadOrder"), provider.get("loadOrder")
            if type(order) is int and type(earlier) is int and order < earlier:
                notes.append(f"Load {other} before {key}")
                suspects.append(name)
    while edges:
        ready = {key for key, parents in edges.items() if not parents.intersection(edges)}
        if not ready:
            notes.append("Circular or blocked add-on dependencies · " + ", ".join(sorted(edges)[:8]))
            suspects.extend(manifests[k][0] for k in edges)
            break
        for key in ready:
            edges.pop(key)
    return list(dict.fromkeys(suspects)), notes[:12]
