"""Local repair history and an allowlisted, plain text report for testers."""
from __future__ import annotations

import json
import platform
import tempfile
import time
from pathlib import Path

from ezgd import __version__
from ezgd.library import deep_history, repairs
from ezgd.library.fixgen import SYMPTOMS

STATES = {"fixed": "Appears fixed", "trying": "Testing in gameplay", "not_fixed": "Unresolved",
          "changed": "Changes awaiting verification", "seen": "Could not confirm the problem",
          "cancelled": "Stopped", "nothing": "No change", "error": "Incomplete"}
TYPES = {"compat": "compatibility settings", "launch_args": "launch options", "executable": "launch file",
         "edits": "configuration", "proton_version": "Proton version", "winetricks": "runtime",
         "registry": "registry"}
RESULTS = {"ran", "crashed", "exited", "cancelled", "error", "symptom"}
VISUALS = {"menu", "loading", "moving", "frozen", "black", "unknown", "error"}
KINDS = {"script_patch", "allow_settings_write", "asset_case", "repair_prefix", "repair_files", "write_file", "edit", "copy_files", "copy_folder", "apply_archive", "set_executable",
         "winetricks", "enable_fix", "launch_args", "restore_setup", "set_overrides", "separate_prefix",
         "reset_prefix", "add_args", "proton", "measure"}


def load(path: Path) -> list[dict]:
    try:
        rows = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return []
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def explanation(run: dict) -> str:
    if run.get("why"):
        return run["why"]
    if run.get("combined"):
        return "Two compatible changes reached startup milestones separately."
    if run.get("adaptive"):
        return "The previous test revealed another possible cause."
    if run.get("generated"):
        return "Suggested for this symptom or game engine."
    if not run.get("overrides"):
        return "Check the current setup before comparing changes."
    return "Compare an alternative setup with the current launch."


def describe(run: dict) -> str:
    verdict = "Passed startup" if repairs.passed(run) else "Did not pass"
    if run.get("outcome") == "cancelled":
        verdict = "Stopped"
    return f"{run.get('label', 'Test')} — {verdict}. {explanation(run)} {run.get('detail', '')}"


def statistics(rows: list[dict]) -> list[str]:
    groups = {}
    for row in rows:
        if row.get("status") in ("cancelled", "error"):
            continue
        group = SYMPTOMS.get(row.get("symptom"), "Unspecified problem")
        groups.setdefault(group, []).append(row)
    lines = []
    for group, attempts in sorted(groups.items()):
        answered = [r for r in attempts if isinstance(r.get("player"), bool)]
        wins = sum(r["player"] for r in answered)
        unresolved = sum(r.get("status") == "not_fixed" and "player" not in r for r in attempts)
        rate = f"{wins}/{len(answered)} player-confirmed ({wins / len(answered):.0%})" if answered else "No feedback yet"
        total = len(attempts)
        lines.append(f"{group} — {wins}/{total} confirmed successes ({wins / total:.0%}) across {total} attempts"
                     f" · {total - len(answered)} unanswered · {unresolved} unresolved without feedback"
                     f" · Among replies: {rate}")
    return lines


def history_text(rows: list[dict]) -> str:
    lines = []
    for row in reversed(rows[-20:]):
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["at"]))
        status = STATES.get(row.get("status"), "Incomplete")
        if "player" in row:
            status = "Verified by player" if row["player"] else "Player reported failure"
        elif row.get("rolled_back"):
            status = "Failed on real launch · repair undone"
        elif row.get("observed_issues"):
            status = "Gameplay check needs review"
        elif row.get("automatic") is False:
            status = "Failed in gameplay"
        elif row.get("play_verified"):
            status = "20 minutes of gameplay observed without the startup failure"
        elif "automatic" in row:
            status = "Clean session, unconfirmed"
        topic = SYMPTOMS.get(row.get("symptom"), "Automatic diagnosis")
        lines.append(f"{when} · {topic} · {status}\n{row.get('change') or 'No setup kept'}")
        if row.get("skipped_deep"):
            lines.append(f"Skipped {row['skipped_deep']} setups after The Brain reviewed failed Deep tests.")
        if row.get("play_note"):
            lines.append(row["play_note"])
    return "\n\n".join(lines)


CAUSES = {"memory-pressure", "memory-growth", "fps-drop", "recurring-crash", "none-connected", "disconnected", "lost-handle", "unavailable", "none-seen", "doubled",
          "doubled-steam", "ok", "steam-off", "firewall", "tls", "listening-only", "no-network",
          "not-seen", "silent", "no-stream", "muted-output", "muted-stream", "other-output", "save-load",
          "save-load-suspected", "join-failed", "controller-interruption", "freeze", "crash", "unknown"}
MILESTONES = {"Proton started", "graphics started", "game window opened", "drawing frames", "game loaded"}


def play_summary(played):
    if not played or type(played.get("seconds")) is not int:
        return ""
    lines = [f"Gameplay observation · {played['seconds']}s"]
    if played.get("timer") in ("player", "game", "menu", "launch"):
        lines.append("timed from " + played["timer"])
    for field in ("samples", "peak_mb", "disconnects", "connections"):
        if type(played.get(field)) is int:
            lines.append(f"{field} = {played[field]}")
    lines.extend(cause for cause in played.get("issues", []) if cause in CAUSES)
    return " · ".join(lines)


def share_text(diagnosis: dict, verdict: dict | None, runs: list[dict]) -> str:
    """Never include raw titles, reasons, device names, paths, arguments, screenshots or game output."""
    v = verdict or {}
    symptom = v.get("symptom", diagnosis.get("symptom"))
    lines = [f"EZ Game Downloader {__version__} · {platform.system()}",
             SYMPTOMS.get(symptom, "Unspecified problem"), STATES.get(v.get("status"), "Diagnosis only")]
    if v.get("mode") in ("quick", "standard", "deep", "super_deep"):
        lines.append("Mode · " + v["mode"])
    if summary := play_summary(diagnosis.get("played")):
        lines.append(summary)
    run = diagnosis.get("run") or {}
    for field in ("seconds", "exit_code"):
        if type(run.get(field)) is int:
            lines.append(f"Last launch {field} = {run[field]}")
    findings = v.get("findings") or diagnosis.get("findings") or []
    lines.append(f"Checks unavailable = {sum(str(f.get('key')).startswith('rule-error:') for f in findings)}")
    for f in findings[:12]:
        kind = (f.get("fix") or {}).get("kind")
        if kind in KINDS:
            lines.append(f"Suggested {kind} · evidence {f['confidence']:.0%}")
    lines.append(f"Applied actions = {len(v.get('applied') or [])} · failed actions = {len(v.get('failures') or [])}")
    categories = {"permission": "Access denied", "denied": "Access denied", "space": "Storage",
                  "backup": "Backup", "prefix": "Proton prefix", "winetricks": "Runtime install",
                  "runtime": "Runtime install", "archive": "Archive", "timeout": "Timeout",
                  "timed out": "Timeout", "config": "Configuration", "installer": "Installer"}
    for failure in (v.get("failures") or [])[:12]:
        category = next((label for word, label in categories.items() if word in str(failure).lower()), "Other")
        lines.append("Failed action · " + category)
    from ezgd.library.controller_log import EVENTS
    if symptom == "controller":
        events = [EVENTS[event] for event in diagnosis.get("controller_events", []) if event in EVENTS]
        if events:
            lines.append("Steam Input — " + " → ".join(events))
    for i, r in enumerate(runs[:100], 1):
        kinds = [name for key, name in TYPES.items() if key in (r.get("overrides") or {})]
        action = ", ".join(kinds) or "current setup"
        outcome = r.get("outcome")
        picture = r.get("picture")
        seconds = r.get("seconds")
        parts = [f"{i}. {action}", outcome if outcome in RESULTS else "unknown",
                 picture if picture in VISUALS else "no picture data"]
        if type(seconds) is int:
            parts.append(f"{seconds}s")
        if (r.get("probe") or {}).get("cause") in CAUSES:
            parts.append(r["probe"]["cause"])
        parts.extend(step for step in r.get("progress", []) if step in MILESTONES)
        for field in ("fps", "low1", "spikes_per_min"):
            value = (r.get("perf") or {}).get(field)
            if type(value) in (int, float):
                parts.append(f"{field}={value:.1f}")
        if r.get("comparable") is False:
            parts.append("different test environment")
        if r.get("stuck"):
            parts.append("stuck")
        if r.get("confirmed"):
            parts.append("passed twice")
        if r.get("rejected"):
            parts.append("failed confirmation")
        lines.append(" · ".join(parts))
    return "\n".join(lines)


def save(folder: Path, text: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder, mode="w", encoding="utf-8", prefix="EZGD-diagnosis-",
                                     suffix=".txt", delete=False) as out:
        out.write(text)
    return Path(out.name)


def benchmark(rows):
    """One latest non-cancelled Super Deep result per game, build, symptom and hardware."""
    cases = {}
    for row in rows:
        if row.get("mode") != "super_deep" or row.get("status") == "cancelled":
            continue
        key = (row.get("entry"), row.get("build"), row.get("symptom"), row.get("hardware"))
        cases[key] = row
    by_symptom = {}
    total = dict(cases=0, startup=0, gameplay=0, confirmed=0, failed=0, unanswered=0)
    api_cases = api_confirmed = 0
    for row in cases.values():
        player = row.get("player") if row.get("confirmed_setup") is True else None
        failed = (player is False or row.get("rolled_back") or row.get("automatic") is False
                  or row.get("status") in ("not_fixed", "error") or row.get("observed_issues"))
        outcome = dict(cases=1, startup=int(bool(row.get("menu_verified"))),
                       gameplay=int(bool(row.get("play_verified")) and not failed),
                       confirmed=int(player is True and not failed), failed=int(bool(failed)),
                       unanswered=int(player is None and not failed))
        if row.get("api_blockers"):
            api_cases += 1
            api_confirmed += outcome["confirmed"]
        summary = by_symptom.setdefault(row.get("symptom", ""), dict.fromkeys(total, 0))
        for k, count in outcome.items():
            summary[k] += count
            total[k] += count
    return dict(total, by_symptom=by_symptom, api_cases=api_cases, api_confirmed=api_confirmed,
                after_deep=deep_history.recovery_stats(rows),
                rate=round(100 * total["confirmed"] / total["cases"], 1) if cases else None)
