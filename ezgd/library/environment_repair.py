"""Build replacement environments off to the side and keep the originals for recovery."""
from __future__ import annotations

import os
import shutil
import tempfile
import time
from pathlib import Path

from ezgd.library import advanced, diagnose, saves, trial_lab as lab
from ezgd.platform.proton import prefix_ready


def publish_files(root, originals, staged, cancel=None, *, trial=False):
    """Compare both sides again, then replace with same-filesystem renames. Roll back partial groups."""
    paths = []
    for name, (source, expected) in staged.items():
        dst = advanced.redirect(root / name, root, root)
        previous = originals[name][0]
        if dst.exists() != (previous is not None) or (previous and lab.digest(dst, cancel) != previous):
            raise ValueError("Installed files changed since the scan.")
        if source.is_symlink() or lab.digest(source, cancel) != expected:
            raise ValueError("Archived file changed during verification.")
        paths.append((dst, source))
    backup = Path(tempfile.mkdtemp(prefix=".ezgd-backup-", dir=root)) if not trial else None
    completed = []
    try:
        for dst, source in paths:
            lab.check_cancel(cancel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=dst.parent, delete=False) as tmp:
                temp = Path(tmp.name)
            try:
                shutil.copyfile(source, temp)
                saved = None
                if backup and dst.exists():
                    saved = backup / dst.relative_to(root)
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(dst, saved)
                os.replace(temp, dst)
                completed.append((dst, saved))
            finally:
                temp.unlink(missing_ok=True)
    except BaseException:
        if backup:
            for dst, saved in reversed(completed):
                if saved:
                    os.replace(saved, dst)
                else:
                    dst.unlink(missing_ok=True)
        raise
    return backup


def save_stamp(rows, cancel):
    from ezgd.library import repair_state
    return repair_state.digest([(name, lab.digest(path, cancel)) for path, name, _, _ in rows])


def migrate(source, dest, cancel):
    rows = saves.collect(source)
    stamp = save_stamp(rows, cancel)
    base = saves.users_dir(dest)
    for path, name, _, _ in rows:
        lab.check_cancel(cancel)
        target = advanced.redirect(base / name, dest, dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        if lab.digest(target, cancel) != lab.digest(path, cancel):
            raise ValueError("Could not verify migrated game data.")
    return stamp


def build_prefix(library, eid, seed, verbs, cancel, *, runner=None):
    current = library.prefix_dir(eid)
    if current.is_symlink() or seed.parent.parent != current.parent or current == seed:
        raise ValueError("Invalid prefix destination.")
    lab.check_cancel(cancel)
    options = {"proton_name": runner} if runner else {}
    if not library.init_prefix(eid, seed, **options):
        raise ValueError("Could not initialize a clean Proton prefix.")
    installed = diagnose.installed_verbs(current)
    components = sorted({v for v in [*installed, *verbs] if advanced.runtime_verbs([v])
                         and not v.startswith("win")})
    if components:
        lab.check_cancel(cancel)
        log = library.paths.logs / f"trial-{eid}.log"
        if library._winetricks_into(eid, components, seed, log, **options) != 0:
            raise ValueError("Runtime reconstruction failed.")
    if not prefix_ready(seed):
        raise ValueError("Replacement prefix incomplete.")
    return migrate(current, seed, cancel)


def promote(library, eid, seed, fingerprint, cancel):
    current = library.prefix_dir(eid)
    if (library.is_running(eid) or current.is_symlink() or seed.is_symlink() or not prefix_ready(seed)
            or seed.parent.parent != current.parent or save_stamp(saves.collect(current), cancel) != fingerprint):
        raise ValueError("The prefix or saved games changed during testing.")
    backup = current.with_name(f"{current.name}.old-{time.time_ns()}")
    lab.check_cancel(cancel)
    current.rename(backup)
    try:
        seed.rename(current)
    except BaseException:
        backup.rename(current)
        raise
    return backup


def directories(prefix, requested):
    """Create only recognized Windows user directories in this prefix."""
    root = saves.users_dir(prefix) / "steamuser"
    for name in requested:
        if name not in {"Documents", "Saved Games", "AppData/Local", "AppData/Roaming", "AppData/LocalLow"}:
            raise ValueError("Unsupported profile directory.")
        target = advanced.redirect(root / name, prefix, prefix)
        target.mkdir(parents=True, exist_ok=True)


def windows_options(entry, evidence, prefix):
    import re
    from ezgd.library import fixgen
    options = []
    if re.search(r"(?i)font.*(?:missing|not found|failed)|failed to (?:load|create) font", evidence):
        options.append(dict(label="Restore Windows fonts", overrides={"winetricks": ["corefonts"]}))
    if re.search(r"(?i)(?:invalid|unsupported|failed to set) locale", evidence):
        options.append(dict(label="Use a UTF-8 locale", overrides={
            "launch_args": fixgen.with_env(entry.launch_args or "", {"LANG": "C.UTF-8", "HOST_LC_ALL": "C.UTF-8"})}))
    missing = []
    for name in ("Saved Games", "Documents", "AppData/LocalLow", "AppData/Roaming", "AppData/Local"):
        if (not (saves.users_dir(prefix) / "steamuser" / name).exists() and re.search(
                r"(?im)^(?=.*(?:not found|missing|cannot create|failed))(?=.*\b" + re.escape(name) + r"\b)",
                evidence.replace("\\", "/"))):
            missing.append(name)
    return options, missing


def mod_signature(entry, names):
    from ezgd.library import repair_state
    root = lab.root_of(entry)
    if not names or not set(names) <= set(lab.plugins(entry)):
        raise ValueError("The add-on list changed.")
    rows = []
    for name in names:
        item = advanced.redirect(root / name, root, root)
        for path in [item] if item.is_file() else item.rglob("*"):
            if path.is_symlink() or len(rows) >= 25000:
                raise ValueError("Cannot safely move these add-ons.")
            if path.is_file():
                rows.append((str(path.relative_to(root)), lab.digest(path)))
    return repair_state.digest(sorted(rows))


def toggle_mods(entry, manifest, report=None):
    from ezgd.library import repair_state
    root = lab.root_of(entry)
    build = repair_state.build(entry)
    if report is not None:
        names = report["conflict"]
        if manifest.exists() or report.get("conflict_hash") != mod_signature(entry, names):
            raise ValueError("The selected add-ons changed. Check again.")
        record = dict(build=build, names=names, folder=f".ezgd-disabled-{time.time_ns()}")
    else:
        record = repair_state.read(manifest)
        if (record.get("build") != build or not record["folder"].startswith(".ezgd-disabled-")
                or not record["folder"][15:].isdigit()):
            raise ValueError("The game changed. Original add-ons remain in the disabled folder.")
    pairs = []
    for name in record["names"]:
        actual = advanced.redirect(root / name, root, root)
        saved = advanced.redirect(root / record["folder"] / name, root, root)
        src, dst = (actual, saved) if report is not None else (saved, actual)
        if not src.exists() or dst.exists():
            raise ValueError("An add-on changed. No files overwritten.")
        pairs.append((src, dst))
    moved = []
    try:
        for src, dst in pairs:
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
            moved.append((src, dst))
        if report is None:
            manifest.unlink()
        else:
            repair_state.write(manifest, record)
    except BaseException:
        for src, dst in reversed(moved):
            dst.rename(src)
        raise


def undo_files(root, backup, staged):
    for name, (_, expected) in staged.items():
        dst = advanced.redirect(root / name, root, root)
        if dst.is_file() and lab.digest(dst) == expected:
            saved = advanced.redirect(backup / name, backup, backup)
            if saved.is_file():
                os.replace(saved, dst)
            else:
                dst.unlink()


def undo_prefix(prefix, backup):
    prefix.rename(prefix.with_name(f"{prefix.name}.interrupted-{time.time_ns()}"))
    backup.rename(prefix)


def save_candidates(library, entry, cancel=None, *, recover=None):
    """Compare matching save slots and export a selected copy outside the live prefix."""
    import hashlib
    import json
    import zipfile
    from ezgd.library import repair_state
    prefix = library.prefix_dir(entry.id)
    current = {name: path for path, name, _, _ in saves.collect(prefix)}
    options = {}
    for row in library.save_backups(entry.id)["backups"][:8]:
        lab.check_cancel(cancel)
        if row.get("entry_id") != entry.id or row.get("title") != entry.title:
            continue
        archive = Path(row["path"])
        if archive.is_symlink():
            continue
        try:
            with zipfile.ZipFile(archive) as z:
                if len(z.infolist()) > 200000:
                    continue
                for info in z.infolist():
                    name = info.filename
                    if (name in options or not saves._safe_member(name) or
                            not name.lower().endswith((".sav", ".save", ".rpgsave", ".rvdata2", ".ess", ".slot"))
                            or not 0 < info.file_size <= 64 << 20):
                        continue
                    path = current.get(name)
                    issue = "Missing" if not path else "Empty" if not path.stat().st_size else ""
                    version = None
                    if not issue and path.stat().st_size <= 4 << 20:
                        raw = path.read_bytes()
                        if raw.lstrip().startswith((b"{", b"[")):
                            try:
                                save = json.loads(raw)
                                if isinstance(save, dict) and type(save.get("saveVersion")) is int:
                                    version = save["saveVersion"]
                            except (ValueError, RecursionError):
                                issue = "Invalid JSON"
                    if not issue and version is None:
                        continue
                    lab.check_cancel(cancel)
                    try:
                        data = z.read(info)
                        archived = json.loads(data) if data.lstrip().startswith((b"{", b"[")) else None
                    except (ValueError, RecursionError, zipfile.BadZipFile):
                        continue
                    if version is not None:
                        if (not isinstance(archived, dict) or type(archived.get("saveVersion")) is not int
                                or archived["saveVersion"] >= version):
                            continue
                        issue = f"Earlier save format {archived['saveVersion']} (current {version})"
                    live = lab.digest(path, cancel) if path else None
                    key = repair_state.digest([entry.id, name, live, hashlib.sha256(data).hexdigest()])
                    if recover == key:
                        folder = library.paths.data / "diagnosis" / "recovered-saves"
                        folder.mkdir(parents=True, exist_ok=True)
                        dest = Path(tempfile.mkdtemp(dir=folder)) / Path(name).name
                        with dest.open("xb") as f:
                            f.write(data)
                        return dest
                    options[name] = dict(key=key, label=f"{issue} · {Path(name).name}", created=row["created"])
                    if len(options) >= 12:
                        break
        except (OSError, zipfile.BadZipFile, RuntimeError, ValueError, RecursionError):
            lab.check_cancel(cancel)
    if recover:
        raise ValueError("The save or backup has changed. Run a new diagnosis.")
    return list(options.values())[:12]
