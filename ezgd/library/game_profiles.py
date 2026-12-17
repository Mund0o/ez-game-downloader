"""Local Super Deep repair profiles. History can reorder supported tests but never supply their contents."""
from __future__ import annotations

from pathlib import Path
import re

from ezgd.library import diagnose, repair_state, trial_lab

# Require a specific signature before generalizing across titles. A generic crash or
# "access violation" with no module is far too common to identify a shared cause.
_SIGNATURE = re.compile(
    r"(?i)\b(?:dxgi_error_[a-z_]+|vk_error_[a-z_]+|mf_e_[a-z_]+|"
    r"unimplemented function [\w.!@?$-]{2,160}|"
    r"(?:[\w.-]{1,100}\.dll)\b(?=.{0,100}(?:missing|not found|failed|exception))|"
    r"(?:missing|failed to load|could not load) (?:library )?['\"]?[\w.-]{1,100}\.dll|"
    r"(?:system\.)?[a-z]+(?:exception|error)\s*:\s*[\w.]{3,80})")


def fingerprint(engine, symptom, evidence):
    tokens = set()
    for line in trial_lab.failures(evidence):
        for match in _SIGNATURE.finditer(line):
            text = match[0].lower()
            if text.endswith(".dll"):
                text = re.search(r"[\w.-]+\.dll$", text)[0]
            tokens.add(text)
    if tokens:
        return repair_state.digest([engine, symptom, sorted(tokens)[:12]])


def inventory(entry, mods):
    """Detect a changed engine or add-on set even when the launcher stayed the same."""
    folder = Path(entry.executable).parent
    def stamp(path):
        try:
            if not path.is_symlink():
                st = path.stat()
                return (st.st_size, st.st_mtime_ns)
        except OSError:
            pass
    modules = [(name, stamp(folder / name)) for name in
               ("UnityPlayer.dll", "GameAssembly.dll", "data.win", "nw.dll", "bin/engine.dll",
                "re_chunk_000.pak", "CrySystem.dll", "Bin64/CrySystem.dll", "bin64/CrySystem.dll",
                "renpy/__init__.py", Path(entry.executable).stem + ".pck")]
    addons = []
    for name in mods[:512]:
        path = Path(entry.install_path) / name
        addons.append((name, stamp(path), stamp(path / "manifest.json") if path.is_dir() else None))
    return dict(engine=diagnose.engine_of(Path(entry.executable)),
                modules=repair_state.digest(modules), mods=repair_state.digest(addons))


def preferences(profile, rows):
    """Most recent decision per distinct installation and test. A later regression vetoes a success."""
    scores = {}
    seen = set()
    for row in reversed(rows):
        old = row.get("game_profile")
        key = row.get("trial_setup")
        if (not isinstance(old, dict) or not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key)
                or old.get("symptom") != profile["symptom"]):
            continue
        exact = old.get("identity") == profile["identity"]
        if not exact and (not profile["failure"] or not profile["engine"] or old.get("failure") != profile["failure"]):
            continue
        pair = (old.get("identity"), key)
        if not isinstance(pair[0], str) or pair in seen:
            continue
        bad = (row.get("rolled_back") or row.get("observed_issues") or row.get("automatic") is False
               or (row.get("confirmed_setup") and row.get("player") is False))
        good = row.get("confirmed_setup") and row.get("player") is True
        if not bad and not good:
            continue
        seen.add(pair)
        # Keep exact-title evidence stronger than any number of weaker matches.
        if exact:
            scores[key] = -100 if bad else 100
        elif abs(scores.get(key, 0)) < 100:
            scores[key] = max(-8, min(8, scores.get(key, 0) + (-1 if bad else 1)))
    return scores


def profile(entry, inventory, binary, environment, symptom, evidence):
    failure = fingerprint(inventory["engine"], symptom, evidence)
    identity = repair_state.digest([getattr(entry, "steam_app_id", None), binary,
                                    (entry.release or {}).get("version"), inventory, symptom, failure,
                                    environment.get("gpu"), environment.get("system"), environment.get("proton"),
                                    entry.launch_method])
    return dict(inventory, identity=identity, failure=failure, symptom=symptom)
