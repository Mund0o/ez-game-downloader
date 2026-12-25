"""Shared Deep repair inputs for isolated trials. Only local evidence may supply actions."""
from __future__ import annotations

import re
from pathlib import Path

from ezgd.library import diagnose, repair_state, tracer
from ezgd.library.manager import merge_overrides


def redirect(path, root, destination):
    """Fail closed: trial paths must not resolve through a link back to the live game."""
    if (not path.is_absolute() or not path.is_relative_to(root) or path == root
            or ".." in path.parts or root.is_symlink() or destination.is_symlink()):
        raise ValueError("Outside the selected installation.")
    rel = path.relative_to(root)
    for base in (root, destination):
        current = base
        for part in rel.parts:
            current /= part
            if current.is_symlink():
                raise ValueError("Linked repair destination.")
        if not current.resolve().is_relative_to(base.resolve()):
            raise ValueError("Outside the copied installation.")
    return destination / rel


def remap(edits, entry, trial, prefix, copy):
    result = []
    for edit in edits:
        path = Path(edit["path"])
        if edit.get("kind") not in {"keyval", "ini", "clean_ini", "move_aside"}:
            raise ValueError("Unsupported configuration edit.")
        if edit["kind"] == "move_aside":
            if not re.search(r"cache|shader", path.name, re.I):
                raise ValueError("Unknown cache.")
        elif path.suffix.lower() not in {".ini", ".cfg", ".config", ".conf"}:
            raise ValueError("Unsupported configuration file.")
        if path.is_relative_to(prefix):
            target = redirect(path, prefix, copy)
        else:
            target = redirect(path, Path(entry.install_path), Path(trial.install_path))
        result.append(dict(edit, path=str(target)))
    return result


def runtime_verbs(verbs):
    allowed = {row[1] for row in diagnose._RUNTIME_DLLS if row[1]}
    allowed.update({"winxp", "win7", "win10", "win11", "corefonts", "tahoma", "cjkfonts", "quartz",
                    "devenum", "wmp11", "xinput", "xact_x64", "faudio", "dotnet35sp1", "dotnet40"})
    return (isinstance(verbs, (list, tuple)) and 0 < len(verbs) <= 12
            and all(isinstance(v, str) and v in allowed for v in verbs))


def evidence_choices(core, entry, ev, diagnosis):
    """Use the same trace, last good run, local memory and findings as Deep."""
    exe = Path(entry.executable)
    trace = core.investigator._trace(ev, exe)
    good = core.investigator._load_good_run(entry.id)
    engine = diagnose.engine_of(exe)
    chain, suspects = core.investigator._trace_suspects(trace, entry, engine, good)
    suspects += core.investigator._finding_suspects(entry.id, diagnosis, trace)
    dismissed = tracer.no_help(core.investigator._memory_path(), trace, engine, entry.title)
    options = [dict(label=s.title, gen_id=s.gen_id, overrides=s.changes(entry))
               for s in sorted(suspects, key=lambda x: -x.confidence)
               if s.key not in dismissed and s.confidence >= .55]
    for finding in diagnosis["findings"]:
        fx = finding.get("fix") or {}
        if min(finding.get("confidence", 0), finding.get("evidence_score", 1)) < .7:
            continue
        if fx.get("kind") == "set_overrides":
            from ezgd.platform.proton import validate_overrides
            try:
                overrides = validate_overrides(fx["value"])
            except ValueError:
                continue
            cfg = entry.compat_config.to_dict()
            cfg["dll_overrides"] = overrides
            options.append(dict(label=finding["title"], overrides={"compat": cfg}))
            continue
        key = {"set_executable": "executable", "launch_args": "launch_args", "winetricks": "winetricks"}.get(fx.get("kind"))
        if key:
            value = fx["value"].split() if key == "winetricks" else fx["value"]
            options.append(dict(label=finding["title"], overrides={key: value}))
    return options, chain, trace


def combine(first, second, entry):
    """Merge only compatible changes. Preserve removals and settings changed by either step."""
    merged = merge_overrides(first, second)
    if not merged:
        return
    if "compat" in first and "compat" in second:
        base = entry.compat_config.to_dict()
        for key, default in base.items():
            a, b = (part["compat"].get(key, default) for part in (first, second))
            if key in ("options", "fixes"):
                removed = (set(default) - set(a)) | (set(default) - set(b))
                merged["compat"][key] = sorted((set(a) | set(b)) - removed)
            elif key != "dll_overrides":
                if a != b and default not in (a, b):
                    return
                merged["compat"][key] = a if b == default else b
    if repair_state.digest(merged) not in {repair_state.digest(first), repair_state.digest(second)}:
        return merged


def record_recipe(data, row, worked):
    """Store opaque selection keys only. Feedback for the same attempt replaces its earlier answer."""
    key, option = row.get("recipe"), row.get("trial_setup")
    if not all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v) for v in (key, option)):
        return
    path = data / "diagnosis" / "recipes.json"
    rows = repair_state.read(path)
    rows.pop(row["id"], None)
    rows[row["id"]] = {"key": key, "option": option, "worked": bool(worked)}
    repair_state.write(path, dict(list(rows.items())[-2000:]))


def recipes(data, key):
    scores = {}
    for row in repair_state.read(data / "diagnosis" / "recipes.json").values():
        if isinstance(row, dict) and row.get("key") == key and isinstance(row.get("option"), str):
            option = row["option"]
            scores[option] = scores.get(option, 0) + (1 if row.get("worked") is True else -1)
    return scores


def recipe_combinations(entry, candidates, votes):
    """Recover confirmed combinations using only options regenerated for this exact game."""
    from itertools import combinations
    targets = {key for key, score in votes.items() if score > 0}
    targets.difference_update(repair_state.digest(c["overrides"]) for c in candidates)
    result = {}
    for size, limit in ((2, 24), (3, 12)):
        for group in combinations(candidates[:limit], size):
            if not targets:
                return result
            ov = group[0]["overrides"]
            for other in group[1:]:
                ov = combine(ov, other["overrides"], entry)
                if not ov:
                    break
            if ov and (key := repair_state.digest(ov)) in targets:
                result[key] = dict(label="Recheck confirmed combination · " +
                                   " + ".join(c["label"] for c in group), overrides=ov)
                targets.remove(key)
    return result


def environment(library, entry):
    """Local comparison only. Driver and runner changes invalidate earlier verification."""
    from ezgd.platform import machine
    profile = machine.profile()
    runner = library._proton_for(entry)
    runner_files = []
    if runner:
        for path in (runner.script, runner.path / "version", runner.path / "files/bin/wine"):
            try:
                st = path.stat()
                runner_files.append((st.st_size, st.st_mtime_ns))
            except OSError:
                runner_files.append(None)
    from ezgd import __version__
    from ezgd.library import investigation
    versions = []
    for tool in library.protons():
        try:
            stamp = tool.script.stat().st_mtime_ns
            versions.append((tool.name, stamp))
        except OSError:
            continue
    runtimes = investigation.runtime_delta(library.prefix_dir(entry.id), None)["missing"]
    return dict(game=repair_state.build(entry), gpu=repair_state.digest(profile.get("gpus")),
                runtimes=repair_state.digest(runtimes), repairs=__version__,
                runners=repair_state.digest(sorted(versions)),
                system=repair_state.digest([profile.get("cpu"), profile.get("kernel"), profile.get("session")]),
                proton=repair_state.digest([runner.name if runner else "", runner_files]))


def drift(old, now):
    return [key for key in ("game", "gpu", "system", "proton", "runners", "runtimes", "repairs")
            if old.get(key) and old[key] != now.get(key)]


def hardware_profile():
    from ezgd.platform import machine
    profile = machine.profile()
    # Only local ranking reads memory size and form factor.
    sizes = [machine._read(str(path)).strip() for path in Path("/sys/class/drm").glob("card*/device/mem_info_vram_total")]
    profile["vram_mb"] = [int(value) // (1024 * 1024) for value in sizes if value.isdecimal()]
    model = machine._read("/sys/class/dmi/id/product_name").strip()
    profile["handheld"] = bool(re.search(r"(?i)^(Jupiter|Galileo|ROG Ally|Legion Go|Steam Deck)", model))
    return profile


def hardware_options(entry, symptom, text, machine):
    from ezgd.library import advisor, fixgen
    from ezgd.platform.machine import gpu_vendor
    gpu = gpu_vendor(machine)
    cpu = machine.get("cpu", {}).get("cores", 0)
    ram = machine.get("ram_gb", 0)
    vram = machine.get("vram_mb", [])
    handheld = machine.get("handheld", False)
    limited = (0 < ram <= 8 or (vram and max(vram) <= 4096) or handheld)
    options = []
    engine = diagnose.engine_of(Path(entry.executable))
    args = entry.launch_args or ""
    if symptom == "slow" or re.search(r"(?i)out of (video )?memory|device.*(?:lost|hung)", text):
        if limited and engine in ("Unity", "Unreal Engine", "Source") and not re.search(r"(?i)resx|screen-width|-w ", args):
            flags = {"Unity": "-screen-width 1280 -screen-height 720", "Source": "-w 1280 -h 720",
                     "Unreal Engine": "-ResX=1280 -ResY=720"}
            options.append(dict(label="Test lower render resolution", overrides={
                "launch_args": advisor.with_game_args(args, flags[engine])}))
        if 0 < cpu <= 4 and "DXVK" in text:
            options.append(dict(label="Reduce background shader compilation load", overrides={
                "launch_args": fixgen.with_env(args, {"DXVK_CONFIG": "dxvk.numCompilerThreads=2"})}))
    if gpu in ("amd", "intel") and re.search(r"(?i)nvapi.*(?:fail|crash|exception)", text):
        cfg = entry.compat_config.to_dict()
        cfg["options"] = sorted((set(cfg["options"]) - {"nvapi"}) | {"no_nvapi"})
        options.append(dict(label="Test without NVAPI", overrides={"compat": cfg}))
    if gpu == "nvidia" and "nvapi" in text.lower() and "not supported" in text.lower():
        cfg = entry.compat_config.to_dict()
        cfg["options"] = sorted((set(cfg["options"]) - {"no_nvapi"}) | {"nvapi"})
        options.append(dict(label="Test NVIDIA API support", overrides={"compat": cfg}))
    return options


def controller_choices(entry, status, probe):
    if status.get("valve") or status.get("profile") == "steam":
        config = entry.compat_config.to_dict()
        config["options"] = sorted(set(config["options"]) - {"no_steaminput", "prefer_sdl"})
        return [dict(label="Restore Steam virtual controller input", overrides={"compat": config})]
    if probe.get("cause") in ("doubled", "doubled-steam", "lost-handle"):
        config = entry.compat_config.to_dict()
        config["options"] = sorted(set(config["options"]) | {"no_hidraw"})
        return [dict(label="Test one controller input path", overrides={"compat": config})]
    return []
