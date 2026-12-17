"""Local observations for Super Deep. Only the validated repair planner supplies actions."""
from __future__ import annotations

import re

from ezgd.library import errorbox, proton_checks, repair_state, trial_lab


def signature(ev, result):
    """Prefer explicit startup failures over noisy Wine warnings and incidental milestones."""
    text = "\n".join((ev.get(k) or "")[-96000:] for k in ("text", "extra", "graphics"))
    dialog = "\n".join(errorbox.messages(text))
    names = proton_checks.missing_libraries(dialog)
    if not names:
        names = proton_checks.missing_libraries(result.get("detail", ""))
    if names:
        code = re.search(r"(?i)error code\s*[:=]?\s*(0x[\da-f]+|\d+)", dialog or result.get("detail", ""))
        return "loader", names[0], code[1] if code else ""
    if calls := proton_checks.stubs(text):
        return "api", sorted(calls)[0], ""
    if ev.get("faults"):
        return "fault", repair_state.digest(ev["faults"][0])[:16], ""
    for kind, pattern in (("graphics", r"device_(?:lost|removed|hung)|vk_error_[a-z_]+"),
                          ("script", r"\b\w+(?:Error|Exception): |script error|traceback \(most recent"),
                          ("fault", r"unhandled exception|access violation|fatal error|crash reporter")):
        if match := re.search(pattern, text + "\n" + result.get("detail", ""), re.I):
            return kind, match[0].lower().strip(), ""
    names = proton_checks.missing_libraries(text)
    if names:
        return "loader", names[0], ""
    return "unknown", "", ""


def same(a, b):
    return a[:2] == b[:2] and (not a[2] or not b[2] or a[2] == b[2])


def relevance(action, cause, report):
    """Lower scores test the observed failure more directly. Preserve ties in planner order."""
    ov = action["overrides"]
    kind, subject, _ = cause
    if kind == "loader":
        for row in report.get("load_failures", ()):
            if row["dll"] == subject:
                if ov.get("proton_version") in row.get("runners", ()) and len(ov) == 1:
                    return -3
                if set(row.get("verbs", ())).intersection(ov.get("winetricks", ())):
                    return -3
        if "executable" in ov or "dll" in action["label"].lower() or "WINEDLLOVERRIDES" in ov.get("launch_args", ""):
            return -2
        if set(ov) == {"proton_version"} or "registry" in ov:
            return -1
        if "winetricks" in ov:
            return 1
    if kind == "graphics" and re.search("dxvk|d3d|vulkan|renderer|graphics", action["label"], re.I):
        return -2
    return 0


def advanced(old, new, old_ev, new_ev):
    if old[0] == new[0] == "unknown":
        return trial_lab.advanced_past(old_ev, new_ev)
    return new[0] != "unknown" and not same(old, new)
