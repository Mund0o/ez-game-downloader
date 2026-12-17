"""Local handoff from Deep to Super Deep. History never supplies launch instructions."""
from __future__ import annotations

import re
import time
from pathlib import Path

from ezgd.library import repair_state, repairs

FAILURES = {"crashed", "exited", "symptom"}


def case_hardware():
    from ezgd.platform import machine
    profile = machine.profile()
    return repair_state.digest([repair_state.hardware(), profile.get("cpu"), profile.get("ram_gb")])


def error_codes(evidence):
    """Only standardized diagnostic identifiers. No raw logs, paths or command strings."""
    codes = set()
    for field in ("text", "extra", "graphics"):
        text = (evidence.get(field) or "")[-32000:]
        codes.update(re.findall(r"\b(?:DXGI_ERROR|VK_ERROR|MF_E|STATUS)_[A-Z_0-9]{2,60}\b", text))
    return sorted(codes)[:3]


def trial_context(library, entry):
    """Identify changes since a trial without storing local paths or settings."""
    from ezgd.library import advanced, game_profiles, trial_lab

    def stamp(path):
        try:
            st = path.stat()
            return st.st_ino, st.st_size, st.st_mtime_ns
        except FileNotFoundError:
            return None

    try:
        folder = Path(entry.executable).parent
        prefix = library.prefix_dir(entry.id) / "pfx"
        configs = sorted((p.name, stamp(p)) for p in folder.iterdir()
                         if p.suffix.lower() in {".ini", ".cfg", ".json", ".toml"})
        tools = sorted((tool.name, stamp(tool.script), stamp(tool.path / "version"))
                       for tool in library.protons())
        inventory = game_profiles.inventory(entry, trial_lab.plugins(entry))
        return repair_state.digest([
            advanced.environment(library, entry), repair_state.context(entry, ""),
            entry.launch_method, entry.steam_app_id, tools, configs, inventory,
            [stamp(prefix / name) for name in ("system.reg", "user.reg", "drive_c/windows/system32")],
            stamp(library.paths.data / "ez-proton"),
        ])
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        # An incomplete fingerprint must not rule out an otherwise usable repair.
        return None


def trial_results(runs, symptom="", observations=None):
    """Save bounded observations under a setup hash, never the command or the raw log."""
    from ezgd.library.repair_reports import CAUSES, MILESTONES, VISUALS
    results = {}
    for run in runs:
        if not run.get("overrides") or not run.get("comparable", True) or run.get("rejected"):
            continue
        key = repair_state.digest(run["overrides"])
        outcome = run.get("outcome")
        if outcome == "symptom":
            probe = run.get("probe") or {}
            if (symptom in {"controller", "online", "no_sound"} and (probe.get("ok") is not False
                    or probe.get("cause") in {"none-connected", "unavailable", "steam-off", "firewall"})):
                continue
            if symptom == "slow" and (not run.get("perf") or run.get("missing_baseline")):
                continue
        if outcome in FAILURES:
            facts = dict(outcome=outcome, progress=[p for p in run.get("progress") or [] if p in MILESTONES][:5])
            if observations and id(run) in observations:
                stamp, codes = observations[id(run)]
                facts["context"] = stamp
                if codes:
                    facts["errors"] = codes
            if run.get("picture") in VISUALS:
                facts["picture"] = run["picture"]
            for field in ("seconds", "exit_code"):
                if type(run.get(field)) in (float, int):
                    facts[field] = run[field]
            cause = (run.get("probe") or {}).get("cause")
            if cause in CAUSES:
                facts["cause"] = cause
            results[key] = facts
        elif repairs.passed(run):
            results[key] = None
    return dict(list(results.items())[-64:])


def failures(rows, entry_id, symptom, context, build):
    """Give older and changed results context. A successful retest supersedes a failure."""
    now = time.time()
    failed = {}
    for row in rows:
        if (row.get("entry") != entry_id or row.get("mode") != "deep" or row.get("symptom") != symptom
                or not eligible(row) or not isinstance(row.get("at"), (int, float))):
            continue
        outcomes = row.get("deep_trials", {})
        if not isinstance(outcomes, dict):
            continue
        if "tested" not in row and row.get("status") == "not_fixed" and isinstance(row.get("failed"), list):
            # Old releases only recorded hashes and did not distinguish inconclusive trials.
            outcomes = {k: {"outcome": "uncertain"} for k in row["failed"] if isinstance(k, str)}
        setup = row.get("trial_setup")
        if isinstance(setup, str) and setup:
            outcomes = dict(outcomes)
            if failed_case(row):
                outcomes[setup] = {"outcome": "gameplay", "rollback": bool(row.get("rolled_back")),
                                   "player": row.get("player") if row.get("confirmed_setup") else None}
            elif recovered(row):
                outcomes[setup] = None
        for key, result in outcomes.items():
            if result is None:
                failed.pop(key, None)
            elif isinstance(result, dict) and result.get("outcome") in (*FAILURES, "gameplay", "uncertain"):
                facts = result.copy()
                prior = facts.pop("context", row.get("trial_context"))
                match = "unknown"
                if prior and context:
                    match = "same" if context == prior else "changed"
                if row.get("case_build", row.get("build")) != build:
                    match = "different build"
                failed[key] = dict(setup=match, days=round((now - row["at"]) / 86400, 1),
                                   attempts=failed.get(key, {}).get("attempts", 0) + 1)
                failed[key].update(facts)
    return failed


def check_advice(cases, advice, *, changed, current_errors):
    """Validate preferences independently of the worker. X keeps the original test order."""
    safe = {}
    for key, (_, prior, score, _) in cases.items():
        choice = advice.get(key)
        if choice not in ("R", "S", "X"):
            continue
        if choice == "S":
            # Only defer a recent, reproducible failure on the same setup. A new
            # option, changed settings or contrary evidence deserves a fresh test.
            if (changed or score > 0 or not prior or prior.get("setup") != "same"
                    or prior.get("outcome") not in FAILURES or not 0 <= prior.get("days", -1) < 7
                    or set(prior.get("errors", [])) != set(current_errors)):
                choice = "X"
        elif choice == "R" and (score < 0 or (prior and prior.get("setup") == "same"
                                              and prior.get("outcome") == "gameplay")):
            # A known regression still needs independent support to get priority.
            choice = "X"
        safe[key] = choice
    if cases and all(safe.get(key) == "S" for key in cases):
        # Unanimous dismissal is not a useful comparison.
        return {}
    return safe


def eligible(row):
    return (row.get("tested", True) and not row.get("protected")
            and row.get("status") in {"fixed", "trying", "changed", "not_fixed", "seen"})


def failed_case(row):
    return (row.get("status") == "not_fixed" or row.get("rolled_back") or row.get("observed_issues")
            or row.get("automatic") is False
            or (row.get("confirmed_setup") is True and row.get("player") is False))


def recovered(row):
    return (row.get("status") in {"fixed", "trying", "changed"}
            and row.get("confirmed_setup") is True and row.get("player") is True
            and not failed_case(row))


def recovery_stats(rows):
    """Rows are in completion order. Count the latest follow-up once per matching case."""
    pending, pairs = {}, {}
    for row in rows:
        if not eligible(row):
            continue
        hardware = row.get("case_hardware") or row.get("hardware")
        build = row.get("case_build") or row.get("build")
        if not hardware or not build or row.get("entry") is None:
            continue
        key = (row["entry"], build, row.get("symptom", ""), hardware)
        if row.get("mode") == "deep":
            if failed_case(row):
                pending[key] = row
            else:
                pending.pop(key, None)
        elif row.get("mode") == "super_deep" and key in pending:
            prior = pending[key]
            if row.get("started", row.get("at", 0)) < prior.get("at", 0):
                continue
            pairs[key] = row
            if recovered(row):
                pending.pop(key)
        elif recovered(row):
            pending.pop(key, None)
    cases = len(pairs)
    confirmed = sum(recovered(row) for row in pairs.values())
    failed = sum(bool(failed_case(row)) for row in pairs.values())
    return dict(cases=cases, confirmed=confirmed, failed=failed, pending=cases - confirmed - failed,
                rate=round(100 * confirmed / cases, 1) if cases else None)
