"""Bounded source repair trials. Only the original Super Deep transaction can publish changes."""
import asyncio
import threading
import time

from ezgd.library import code_lab, code_repair, repair_state, script_repair, source_trace


def active(session):
    settings = session.core.settings.settings
    return (script_repair.SUPER_DEEP_READY and settings.brain_code_repairs and settings.brain_enabled
            and session.core.brain.idle() and not session.core._trial_cancel.is_set()
            and time.monotonic() < session.deadline)


def recalled(session, trace):
    path = session.core._state_file(session.eid, "verified-code")
    prior = repair_state.read(path)
    if prior.get("trace") != trace.key or prior.get("binary") != session.binary:
        return
    for row in reversed(session.core.repair_history(session.eid)["recent"]):
        if row.get("id") == prior.get("attempt"):
            if (row.get("confirmed_setup") is True and row.get("player") is True
                    and not row.get("rolled_back") and not row.get("observed_issues")
                    and row.get("automatic") is not False):
                return prior.get("expression")
            break


async def replay(session, trace, patch):
    session.guard()
    if not active(session) or session.used >= session.budget:
        return "unavailable"
    session.used += 1
    session.step("Testing", "running", "Checking the script in an offline copy" if patch
                 else "Reproducing the script error offline")
    generation = session.core.brain.generation
    stopped = threading.Event()
    cancelled = session.core._trial_cancel

    class Stop:
        @staticmethod
        def is_set():
            settings = session.core.settings.settings
            return (stopped.is_set() or cancelled.is_set() or not settings.brain_enabled
                    or not settings.brain_code_repairs or not script_repair.SUPER_DEEP_READY
                    or session.core.brain.generation != generation or time.monotonic() >= session.deadline)

    try:
        runner = await asyncio.to_thread(session.check_tool, {}, Stop)
        status = await asyncio.to_thread(code_lab.replay, session.entry, session.scratch, trace, patch,
                                         runner, session.deadline, Stop, session.binary)
        if Stop.is_set():
            return "stopped"
    finally:
        stopped.set()
    session.guard()
    session.report.setdefault("code_checks", []).append(status)
    return status


async def investigate(session, trace):
    if not trace or not active(session):
        return
    notes = session.report["notes"]
    if not code_lab.available():
        notes.append("Code tests need Linux with Bubblewrap and prlimit. No generated changes applied.")
        return
    if (session.used + session.confirmations + 1 > session.budget
            or session.entry.launch_args or session.patches or session.layers
            or (session.entry.executable.lower().endswith(".exe")
                and session.entry.launch_method not in ("auto", "proton", "steam"))):
        return
    try:
        site = await asyncio.to_thread(code_repair.locate, session.entry, trace)
        portable = None if site else await asyncio.to_thread(code_repair.portable, session.entry, trace)
        if not site and not portable:
            return
        if await replay(session, trace, None) != "reproduced":
            notes.append("The same crash did not reproduce offline. Scripts left unchanged.")
            return
        if not active(session):
            return
        ref = await session.core.brain.reference(trace.error)
        if ref:
            session.report.setdefault("references", []).append(ref.url + "#" + ref.anchor)
        facts = (ref.fact,) if ref else ()
        previous = problem = ""
        remembered = recalled(session, trace) if site else None
        for attempt in range(min(2, session.limits.edits)):
            if not active(session) or session.used + session.confirmations > session.budget:
                return
            patch = portable
            if site:
                code = remembered if attempt == 0 else None
                if not code:
                    session.step("Investigating", "running", "The Brain · reviewing a small script change")
                    async with asyncio.timeout(min(45., max(0., session.deadline - time.monotonic()))):
                        code = await session.core.brain.write_expression(site, previous, problem, facts)
                session.guard()
                if not code or code == previous or not active(session):
                    return
                patch = code_repair.validate(site, code)
                if patch is None:
                    notes.append("Rejected a script suggestion that failed independent validation.")
                    return
                previous = code
            for _ in range(session.confirmations):
                status = await replay(session, trace, patch)
                if status != "menu":
                    if not site or not status.startswith(("new ", "repeated ")):
                        return
                    problem = status
                    break
            else:
                # Confirm every source dependency is still the one from the original failure.
                await session.verify_source()
                for frame in trace.frames:
                    raw, _ = await asyncio.to_thread(source_trace.read_module, session.entry, frame.name)
                    if script_repair._hash(raw) != frame.source_hash:
                        return
                session.guard()
                if not active(session):
                    return
                session.patches = [patch]
                try:
                    backup = await session.commit_patches()
                finally:
                    session.patches = []
                session.report["code_repair"] = patch.rule
                notes.insert(0, "Verified offline · " + patch.preview)
                if site:
                    try:
                        repair_state.write(session.core._state_file(session.eid, "verified-code"), dict(
                            binary=session.binary, trace=trace.key, expression=patch.new, attempt=session.core._attempt))
                    except OSError:
                        notes.append("Could not save the script recipe.")
                return backup
    except (OSError, ValueError, SyntaxError, RecursionError, OverflowError):
        session.core._check_stop()
        notes.append("The offline script check could not finish. No generated repair was kept.")
