"""Local repair history and an allowlisted, plain text report for testers."""
from __future__ import annotations

import json
import platform
import tempfile
import time
from pathlib import Path

from ezgd import __version__
from ezgd.library import repairs
from ezgd.library.fixgen import SYMPTOMS

STATES = {"fixed": "Appears fixed", "trying": "Testing in gameplay", "not_fixed": "Unresolved",
          "changed": "Changes awaiting verification", "seen": "Could not confirm the problem",
          "cancelled": "Stopped", "nothing": "No change", "error": "Incomplete"}
TYPES = {"compat": "compatibility settings", "launch_args": "launch options", "executable": "launch file",
         "edits": "configuration", "proton_version": "Proton version", "winetricks": "runtime",
         "registry": "registry"}
RESULTS = {"ran", "crashed", "exited", "cancelled", "error", "symptom"}
VISUALS = {"menu", "moving", "frozen", "black", "unknown", "error"}
KINDS = {"repair_files", "write_file", "edit", "copy_files", "copy_folder", "apply_archive", "set_executable",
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
        lines.append(f"{group} — {rate} · {len(attempts)} attempts · {unresolved} unresolved without feedback")
    return lines


def history_text(rows: list[dict]) -> str:
    lines = []
    for row in reversed(rows[-20:]):
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["at"]))
        status = STATES.get(row.get("status"), "Incomplete")
        if "player" in row:
            status = "Verified by player" if row["player"] else "Player reported failure"
        elif "automatic" in row:
            status = "Clean session, unconfirmed" if row["automatic"] else "Failed in gameplay"
        topic = SYMPTOMS.get(row.get("symptom"), "Automatic diagnosis")
        lines.append(f"{when} · {topic} · {status}\n{row.get('change') or 'No setup kept'}")
    return "\n\n".join(lines)


def share_text(diagnosis: dict, verdict: dict | None, runs: list[dict]) -> str:
    """Never include raw titles, reasons, device names, paths, arguments, screenshots or game output."""
    v = verdict or {}
    symptom = v.get("symptom", diagnosis.get("symptom"))
    lines = [f"EZ Game Downloader {__version__} · {platform.system()}",
             SYMPTOMS.get(symptom, "Unspecified problem"), STATES.get(v.get("status"), "Diagnosis only")]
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
