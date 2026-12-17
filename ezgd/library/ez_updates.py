"""Offline, signed EZ-Proton profile updates. Each executable can revert independently."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
from pathlib import Path

from ezgd.core import release_keys
from ezgd.library import repair_state
from ezgd.platform import ez_proton
from ezgd.platform.ez_profiles import OPTIONS

ASSET = "ez-proton-fixes.json"
_LOCK = threading.Lock()


def _file(data):
    return data / "ez-proton" / (ez_proton.NAME + ".json")


def _decode(bundle):
    if not isinstance(bundle, dict) or not isinstance(bundle.get("sig"), str):
        raise ValueError("Invalid EZ-Proton pack.")
    raw = base64.b64decode(bundle["body"], validate=True)
    version = bundle["revision"]
    if (type(version) is not int or not 0 < version <= 999999999 or len(raw) > 512000
            or not release_keys.verify(bundle["sig"], ASSET, str(version), hashlib.sha256(raw).hexdigest())):
        raise ValueError("Invalid EZ-Proton signature.")
    info = json.loads(raw)
    if (info["runner"] != ez_proton.NAME or info["revision"] != version
            or type(info["revision"]) is not int or not isinstance(info["games"], dict)):
        raise ValueError("This pack is for a different EZ-Proton build.")
    for key, value in info["games"].items():
        if not re.fullmatch(r"[1-9][0-9]{0,9}/[a-f0-9]{64}", key) or value not in OPTIONS:
            raise ValueError("Unsupported EZ-Proton game profile.")
    return info["games"]


def install(data, path):
    path = Path(path)
    sig = path.with_name(path.name + ".sig")
    for file, limit in ((path, 512000), (sig, 256)):
        if file.is_symlink() or not file.is_file() or file.stat().st_size > limit:
            raise ValueError("Select the fixes file with its matching .sig file alongside it.")
    raw = path.read_bytes()
    try:
        pack = dict(body=base64.b64encode(raw).decode(), sig=sig.read_text("ascii"),
                    revision=json.loads(raw)["revision"])
        games = _decode(pack)
    except (KeyError, TypeError, RecursionError) as exc:
        raise ValueError("Invalid EZ-Proton pack.") from exc
    with _LOCK:
        state = repair_state.read(_file(data))
        if pack["revision"] <= state.get("revision", 0):
            raise ValueError("This pack is already installed or superseded.")
        prior = state.get("current")
        blocked = state.get("blocked", [])
        repair_state.write(_file(data), dict(current=pack, previous=prior, previous_blocked=blocked,
                                             revision=pack["revision"], blocked=[]))
    return len(games)


def match(data, app_id, exe):
    """Recheck signatures on use. No executable hashing unless the title is in the pack."""
    if not app_id:
        return
    state = repair_state.read(_file(data))
    if not state.get("current"):
        return
    try:
        digest = None
        rejected = set()
        for group, skip in (("current", "blocked"), ("previous", "previous_blocked")):
            pack = state.get(group)
            if not pack:
                return
            games = _decode(pack)
            prefix = f"{app_id}/"
            if not any(k.startswith(prefix) for k in games):
                return
            if not digest:
                with Path(exe).open("rb") as f:
                    digest = hashlib.file_digest(f, "sha256").hexdigest()
            key = prefix + digest
            if key not in games:
                return
            if key in state.get(skip, []):
                rejected.add(games[key])
            elif games[key] not in rejected:
                return dict(game=key, profile=games[key], revision=pack["revision"])
    except (ValueError, OSError, TypeError, KeyError, RecursionError):
        return


def rollback(data, applied):
    """Only quarantine the exact revision that failed. A newer pack must survive a late exit."""
    with _LOCK:
        state = repair_state.read(_file(data))
        for group, skip in (("current", "blocked"), ("previous", "previous_blocked")):
            if (state.get(group) or {}).get("revision") == applied["revision"]:
                key = applied["game"]
                if key in state[skip]:
                    return False
                state[skip].append(key)
                repair_state.write(_file(data), state)
                return True
    return False
