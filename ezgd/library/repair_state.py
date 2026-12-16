"""Private per-game repair data. Never included in shared reports."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
from pathlib import Path

from ezgd.library import repairs


def read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write(path: Path, data: dict):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
        name = Path(tmp.name)
        try:
            json.dump(data, tmp)
            tmp.close()
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)


def digest(data) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def build(entry) -> str:
    exe = Path(entry.executable or "")
    try:
        stat = exe.stat() if exe.is_file() else None
    except OSError:
        stat = None
    return digest([entry.added_at, str(exe), (entry.release or {}).get("version"),
                   (stat.st_size, stat.st_mtime_ns) if stat else None])


def hardware() -> dict:
    from ezgd.platform import machine
    profile = machine.profile()
    return {k: profile.get(k) for k in ("gpus", "kernel", "session", "distro")}


def context(entry, symptom):
    return digest([build(entry), repairs.launch_settings(entry), hardware(), symptom,
                   entry.controller_profile, entry.controller_layout])


def save_undo(path, entry, before, journal):
    current = repairs.launch_settings(entry)
    if not journal and current == {k: before.get(k) for k in current}:
        return
    files = []
    for target, (original, expected) in journal.items():
        files.append({"path": str(target.absolute()), "resolved": str(target.resolve()),
                      "original": base64.b64encode(original).decode() if original is not None else None,
                      "hash": hashlib.sha256(expected).hexdigest()})
    write(path, {"before": before, "build": build(entry), "files": files})


def undo_data(path, entry, prefix):
    data = read(path)
    if data.get("build") != build(entry) or not isinstance(data.get("before"), dict):
        raise ValueError("The installed game changed. Check it again before restoring settings.")
    roots = [root.resolve() for root in (prefix, Path(entry.install_path) if entry.install_path else None)
             if root and root.is_dir() and root.parent != root]
    journal, skipped = {}, []
    for saved in data["files"]:
        target = Path(saved["path"])
        try:
            resolved = target.resolve()
            if (target.is_symlink() or str(resolved) != saved["resolved"]
                    or not any(resolved.is_relative_to(root) for root in roots)
                    or not target.is_file() or target.stat().st_size > 5 * 1024 * 1024):
                skipped.append(target.name)
                continue
            current = target.read_bytes()
            if hashlib.sha256(current).hexdigest() != saved["hash"]:
                skipped.append(target.name)
                continue
            raw = saved["original"]
            journal[target] = (base64.b64decode(raw, validate=True) if raw is not None else None, current)
        except (OSError, RuntimeError):
            skipped.append(target.name)
    return data["before"], journal, skipped


def system_changes(entry):
    profile = hardware()
    drivers = sorted(g.get("driver", "") for g in profile.get("gpus") or [])
    facts = {"drivers": drivers, "session": profile.get("session"),
             "game_version": (entry.release or {}).get("version") or None}
    if entry.executable:
        exe = Path(entry.executable)
        try:
            facts["binary_build"] = str(exe.stat().st_mtime_ns)
            settings = sorted((p.name, p.stat().st_mtime_ns, p.stat().st_size)
                              for p in exe.parent.glob("*.ini") if p.is_file())
            facts["config_stamp"] = digest(settings)[:10]
        except OSError:
            pass
    return facts
