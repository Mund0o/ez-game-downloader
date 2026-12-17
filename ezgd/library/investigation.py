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
        fault = ev["faults"][0]
        return "fault", repair_state.digest([fault.get(k) for k in ("module", "offset", "code")])[:16], ""
    clues = ev.get("crash_clues", {})
    if clues.get("stack"):
        return "fault", repair_state.digest(clues["stack"][:3])[:16], ""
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
    if "executable" in ov:
        from pathlib import Path
        if Path(ov["executable"]).name.lower() in report.get("implicated", []):
            return -3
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


def experiments(focus, rows, environment):
    """Derive testable predictions. A filename can select only a built-in runtime mapping."""
    from ezgd.library import advanced, diagnose
    ideas, actions = [], []
    kind, subject, _ = focus
    if kind == "loader":
        for row in rows or [dict(dll=subject)]:
            row["verbs"] = []
            for name in [*row.get("dependencies", []), row["dll"]]:
                package = diagnose._runtime_for(name)
                if not package or not advanced.runtime_verbs([package[0]]):
                    continue
                verb, product = package
                row["verbs"].append(verb)
                ideas.append(f"{name} may require {product}. Check whether the load failure clears.")
                if verb != "dotnet48":  # keep the existing explicit evidence requirement
                    actions.append(dict(label="Test dependency · " + product, overrides={"winetricks": [verb]}))
            if row.get("elsewhere") or row.get("game") or row.get("prefix"):
                ideas.append("A library is present. Compare lookup locations, architecture and imports.")
            if row.get("runners"):
                ideas.append("Compare verified runners that supply the missing library.")
        if not ideas:
            ideas.append("Trace the requested module and compare the game's own libraries with the runner.")
    elif kind == "api":
        ideas.append("Compare implementations of the failing Windows function across verified runners.")
    elif kind == "graphics":
        ideas.append("Check whether the device error disappears with a different graphics path.")
    elif kind == "fault":
        ideas.append("Compare the failing module and stack across isolated configurations.")
    elif kind == "script":
        ideas.append("Reproduce the script failure and check the failing source location in isolation.")
    for verb in environment.get("missing", ()):
        if advanced.runtime_verbs([verb]) and verb != "dotnet48":
            ideas.append("The copy lacks " + verb + ". Check parity with the original environment.")
            actions.insert(0, dict(label="Match installed runtime · " + verb, overrides={"winetricks": [verb]}))
    return ideas, actions


def installer_failure(result):
    """Only a failed setup can implicate an installer. Never infer a game failure from it."""
    if result.get("outcome") != "error" or not result.get("overrides", {}).get("winetricks"):
        return
    text = result.get("detail", "").lower()
    if "installing " not in text and "installer" not in text:
        return
    status = re.search(r"(?:error|status)\s+(\d{1,8})", text)
    for token, reason in (("damaged or has changed", "integrity"), ("could not be downloaded", "network"),
                          ("drive is full", "disk space"), ("kind of prefix", "incompatible prefix"),
                          ("could not run", "prefix startup"), ("closed before", "cancelled")):
        if token in text:
            return reason
    return "installer status " + status[1] if status else "installer aborted"


def installer_key(ov, runner, fresh):
    return repair_state.digest([ov.get("proton_version") or runner, fresh, ov.get("winetricks")])


def crash_clues(ev, handoff):
    """Extract only module basenames and standardized codes from fresh crash output."""
    stack = []
    text = (ev.get("extra") or "")[-160000:] + "\n" + (ev.get("text") or "")[-64000:]
    for line in text.splitlines():
        if not re.search(r"(?i)callstack|stacktrace|faulting|exception|^\s*(?:#\d+|0x[\da-f]+|=>)", line[:256]):
            continue
        for name in re.findall(r"(?i)\b[\w.-]{1,96}\.(?:dll|exe)\b", line[:1024]):
            if name.lower() not in stack:
                stack.append(name.lower())
            if len(stack) >= 12:
                break
        if len(stack) >= 12:
            break
    children = [n.lower() for n in handoff if re.fullmatch(r"[\w .-]{1,120}\.exe", n, re.I)][:12]
    modules = [f.get("module", "").lower() for f in ev.get("faults", [])]
    implicated = [name for name in children if name in stack or name in modules]
    return dict(stack=stack, children=children, implicated=implicated)


def runtime_delta(original, trial):
    """Compare the two runtime inventories before installing any trial components."""
    from ezgd.library import advanced

    def verbs(root):
        found = set()
        for rel in ("pfx/winetricks.log", "winetricks.log", "wine/winetricks.log"):
            try:
                path = advanced.redirect(root / rel, root, root)
                if path.is_file() and path.stat().st_size <= 256000:
                    with path.open("rb") as fh:
                        for item in fh.read(256000).decode("utf-8", "replace").splitlines():
                            if advanced.runtime_verbs([item.strip()]):
                                found.add(item.strip())
            except (OSError, RuntimeError, ValueError):
                continue
        return found

    a, b = verbs(original), verbs(trial)
    return dict(missing=sorted(a - b)[:12], extra=sorted(b - a)[:12])
