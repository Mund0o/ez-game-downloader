"""Bounded source repair trials. Only the original Super Deep transaction can publish changes."""
import asyncio
from dataclasses import dataclass
import threading
import time

from ezgd.library import code_lab, code_repair, repair_state, script_repair, source_trace


def active(session):
    settings = session.core.settings.settings
    return (script_repair.SUPER_DEEP_READY and settings.brain_code_repairs and settings.brain_enabled
            and session.core.brain.idle() and not session.core.fixing._trial_cancel.is_set()
            and time.monotonic() < session.deadline)


def recalled(session, trace):
    path = session.core.fixing._state_file(session.eid, "verified-code")
    prior = repair_state.read(path)
    if prior.get("trace") != trace.key or prior.get("binary") != session.binary:
        return
    for row in reversed(session.core.fixing.repair_history(session.eid)["recent"]):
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
    cancelled = session.core.fixing._trial_cancel

    class Stop:
        # Steam can start a game through a separate process. Check its marker
        # without scanning the running directory on every file in a large copy.
        next_check = 0.

        @classmethod
        def is_set(cls):
            now = time.monotonic()
            if now >= cls.next_check:
                cls.next_check = now + .1
                if not session.core.brain.idle():
                    stopped.set()
            settings = session.core.settings.settings
            return (stopped.is_set() or cancelled.is_set() or not settings.brain_enabled
                    or not settings.brain_code_repairs or not script_repair.SUPER_DEEP_READY
                    or session.core.brain.generation != generation or now >= session.deadline)

    try:
        runner = await asyncio.to_thread(session.check_tool, session.with_runner({}), Stop)
        status = await asyncio.to_thread(code_lab.replay, session.entry, session.scratch, trace, patch,
                                         runner, session.deadline, Stop, session.binary)
        if Stop.is_set():
            return "stopped"
    finally:
        stopped.set()
    session.guard()
    session.report.setdefault("code_checks", []).append(status)
    return status


@dataclass(frozen=True)
class PendingEdit:
    """Hold the proposal in memory until the owning attempt has durable rollback tracking."""
    session: object
    trace: source_trace.Trace
    patch: script_repair.Patch
    transaction: script_repair.Transaction
    generation: int

    async def publish(self):
        session, patch, tx = self.session, self.patch, self.transaction
        core, eid = session.core, session.eid
        await session.verify_source()
        for frame in self.trace.frames:
            raw, _ = await asyncio.to_thread(source_trace.read_module, session.entry, frame.name)
            if script_repair._hash(raw) != frame.source_hash:
                raise ValueError("A script changed after the last test.")
        if patch.rule == "linux-asset" and await asyncio.to_thread(
                code_repair.portable, session.entry, self.trace) != patch:
            raise ValueError("The asset path changed after the last test.")
        session.guard()
        attempt = tx.record["attempt"]
        follow = core.play._followups().get(str(eid), {})
        recent = core.fixing.repair_history(eid)["recent"]
        if (not active(session) or core.brain.generation != self.generation or not attempt
                or not recent or recent[-1].get("id") != attempt or recent[-1].get("code_repair") != patch.rule
                or recent[-1].get("status") not in ("fixed", "trying")
                or core.fixing._attempt != attempt or follow.get("attempt") != attempt
                or "script_patch" not in follow.get("keys", [])
                or repair_state.read(core.fixing._state_file(eid, "watch")).get("attempt") != attempt):
            raise ValueError("Testing stopped or tracking is unavailable.")
        # No awaits between the last checks, backup and atomic replacement.
        try:
            tx.add(patch)
            tx.keep()
        except (ValueError, OSError):
            tx.rollback()
            raise
        if patch.rule == "generated-guard":
            try:
                repair_state.write(core.fixing._state_file(eid, "verified-code"), dict(
                    binary=session.binary, trace=self.trace.key, expression=patch.new, attempt=attempt))
            except OSError:
                session.report["notes"].append("Could not save the script recipe.")


async def investigate(session, trace):
    if not trace or not active(session):
        return
    generation = session.core.brain.generation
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
                session.guard()
                if not active(session) or session.core.brain.generation != generation:
                    return
                core = session.core
                tx = script_repair.Transaction(core.paths.data, session.entry, core.fixing._attempt)
                core.fixing._pending_code = PendingEdit(session, trace, patch, tx, generation)
                session.report["code_repair"] = patch.rule
                notes.insert(0, "Verified offline · " + patch.preview)
                return tx.path.name
    except (OSError, ValueError, SyntaxError, RecursionError, OverflowError):
        session.core.fixing._check_stop()
        notes.append("The offline script check could not finish. No generated repair was kept.")
