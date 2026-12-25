"""Repairs: finding out what is wrong with a game, trying setups, applying the one that works, and undoing it.

One check runs at a time (``_testing``): it owns the test copies, the stop button (``_trial_cancel``) and the record of
its attempt (``_attempt``). Everything it changes is noted down first, so it can be taken back; what the next sessions
say about it comes from ``play_watch``, and following one error after another is the ``investigator``'s job."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import threading
import time
from pathlib import Path

from ezgd.core.fsutil import save_json as _save_json
from ezgd.core.part import CorePart
from ezgd.core.settings import download_folder
from ezgd.library import deep_history, gameplay, repair_planner, repair_reports, repair_state, repairs, script_repair
from ezgd.library.manager import LibraryError
from ezgd.platform import IS_WINDOWS
from ezgd.sources.base import SourceError

log = logging.getLogger(__name__)


class QuickCheckComplete(Exception):
    """The short test budget ended without enough evidence to keep a setup."""


class RepairStopped(Exception):
    """Cooperative cancellation at a safe boundary."""


class ProtectionStopped(SourceError):
    """A fresh launch reported an anti-cheat failure. Preserve its guidance."""


def _duration(seconds: int) -> str:
    """70 → "70 s", 240 → "4 min", 390 → "6.5 min"."""
    if seconds < 100:
        return f"{seconds} s"
    m = round(seconds / 60, 1)
    return f"{m:g} min"


def _change_key(ov: dict, exe: str | None = None) -> str:
    """Two overrides with the same effect compare equal: key and list order left out, and the "game DLLs" fix
    counted as the DLL overrides it stands for (the trace sets dwmapi=n,b, the checks switch on game_dlls)."""
    norm = {}
    for k, v in (ov or {}).items():
        if k == "compat" and isinstance(v, dict):
            c = dict(v)
            dlls = {p.strip().lower() for p in (c.get("dll_overrides") or "").split(";") if p.strip()}
            fixes = set(c.get("fixes") or [])
            if "game_dlls" in fixes and exe:
                from ezgd.platform.proton import suggest_dll_overrides
                dlls |= {f"{d}=n,b" for d in suggest_dll_overrides(Path(exe)).found}
                fixes.discard("game_dlls")
            c["dll_overrides"], c["fixes"] = sorted(dlls), sorted(fixes)
            norm[k] = {kk: sorted(vv) if isinstance(vv, list) else vv for kk, vv in c.items()}
        else:
            norm[k] = sorted(v) if isinstance(v, list) else v
    return json.dumps(norm, sort_keys=True, default=str)


class Fixing(CorePart):
    def __init__(self, core):
        super().__init__(core)
        self._testing_task: asyncio.Task | None = None      # the check that runs now
        self._attempt: str | None = None                    # … and the repair attempt it records
        self._config_undo: dict[int, tuple[float, dict]] = {}       # what the last repair changed, to take it back

    def _stops_with_the_app(self) -> None:
        """This long job (asked for by the interface) is cancelled when the app shuts down, before the database
        closes — not left to find it closed (seen in a friend's log)."""
        task = asyncio.current_task()
        if task is not None:
            self.core._import_tasks.add(task)
            task.add_done_callback(self.core._import_tasks.discard)

    @contextlib.asynccontextmanager
    async def _testing(self, entry_id: int):
        """One owner for the shared prefix tests, watch settings and cancellation event."""
        owner = asyncio.current_task()
        if getattr(self, "_testing_task", None) is owner:
            yield
            return
        while self.core.play._investigating:
            self._trial_cancel.set()
            await asyncio.sleep(0.1)
        if getattr(self, "_testing_task", None):
            raise SourceError("Another game check is running. Stop it first.")
        self._testing_task = owner
        self._trial_cancel = threading.Event()
        self.library.trial_evidence.pop(entry_id, None)
        self.library.perf_baseline.pop(entry_id, None)
        self._slow_setups = set()
        self._trial_log = []
        self._deep_observations = {}
        self._refresh_trials = True
        self._attempt = None
        self._pending_code = None
        try:
            if self.core.brain.task:
                await self.core.brain.cancel()
            yield
        finally:
            try:
                if self._pending_code is not None:
                    self._discard_code_tracking(entry_id, self._attempt)
            finally:
                self._pending_code = None
                self._testing_task = None
                self._attempt = None

    def _discard_code_tracking(self, entry_id, attempt):
        """An interrupted proposal must never be credited or watched as an applied fix."""
        pending = self.core.play._followups()
        if pending.get(str(entry_id), {}).get("attempt") == attempt:
            pending.pop(str(entry_id))
            self.core.play._write_followups(pending)
        for kind in ("watch", "super-deep"):
            path = self._state_file(entry_id, kind)
            if repair_state.read(path).get("attempt") == attempt:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    log.warning("Cannot clear incomplete repair metadata")
        rows = repair_reports.load(self._attempts_path())
        for row in reversed(rows):
            if row.get("id") == attempt:
                row.update(status="error", code_repair=None, change="", keys=[], menu_verified=False,
                           report="The script repair could not be completed.")
                try:
                    _save_json(self._attempts_path(), rows)
                except OSError:
                    log.warning("Cannot mark the incomplete script repair")
                break

    def _check_stop(self):
        owner = getattr(self, "_testing_task", None)
        if owner and owner is not asyncio.current_task():
            raise SourceError("A game check is running. Stop it before making changes.")
        if owner and self._trial_cancel.is_set():
            raise RepairStopped()

    async def _test_setup(self, entry_id, cand, n, cancel, **kw):
        self._check_stop()
        self.library.trial_evidence.get(entry_id, {}).pop(n, None)
        key = self._key(cand["overrides"])
        if getattr(self, "_attempt", None) and self._mode == "quick":
            if len(self._trial_log) >= 4:
                raise QuickCheckComplete
            kw.update(seconds=30, early=True)
        if key in self._slow_setups:
            kw["seconds"] = self.core.PATIENT_SECONDS
        lab = kw.get("lab")
        if (getattr(self, "_attempt", None) and self._mode == "deep" and cand["overrides"]
                and getattr(self, "_refresh_trials", True)):
            self._refresh_trials = False
            self._trial_context = await asyncio.to_thread(
                deep_history.trial_context, self.library, self.library.get(entry_id))
        runner = lab.launch if lab else self.library.run_trial
        result = await asyncio.to_thread(runner, entry_id, cand, n, cancel,
                                         **{k: v for k, v in kw.items() if k != "lab"})
        self._check_stop()
        from ezgd.library import anticheat
        evidence = self.library.trial_evidence.get(entry_id, {}).get(n, {})
        failure = anticheat.classify((evidence.get("text") or "") + "\n" + (evidence.get("extra") or ""))
        if failure:
            raise ProtectionStopped(f"{failure[1]} · " + anticheat.advice(failure))
        if (result.get("outcome") == "ran" and result.get("stuck") and not kw.get("seconds")
                and (lab is None or lab.used < lab.budget)
                and result.get("picture") not in ("frozen", "error")
                and (result.get("seconds") or 0) < self.core.PATIENT_SECONDS
                and ("graphics started" in (result.get("progress") or [])
                     or "game window opened" in (result.get("progress") or []))):
            self._slow_setups.add(key)
            return await self._test_setup(entry_id, dict(cand, label=cand["label"] + " (longer)"),
                                          n, cancel, **kw)
        if (self.library.trial_symptom == "black_screen" and result["outcome"] == "ran"
                and result.get("picture") not in ("menu", "moving")):
            result.update(outcome="symptom", detail="Could not confirm a visible menu or moving picture.")
        if (not cand["overrides"] and result.get("picture") in ("loading", "black", "frozen")
                and not self.library.trial_symptom and self._attempt and not self._attempt_symptom):
            self.library.trial_symptom = self._attempt_symptom = repair_planner.symptom_for([], result)
        if self.library.trial_symptom in ("loading", "freeze") and result["outcome"] == "ran" and result.get("picture") != "menu":
            result.update(outcome="symptom", detail="Loading never reached a confirmed menu within the test window.")
        if cand.get("why"):
            result["why"] = cand["why"]
        if hasattr(self, "_trial_log"):
            self._trial_log.append(result)
            if getattr(self, "_attempt", None) and self._mode == "deep" and cand["overrides"]:
                self._deep_observations[id(result)] = (self._trial_context, deep_history.error_codes(evidence))
        if (getattr(self, "_attempt", None) and cand["overrides"] and result.get("comparable", True)
                and result.get("outcome") in ("crashed", "exited", "symptom")):
            self._resume_failed.add(repair_state.digest(cand["overrides"]))
            self._checkpoint(entry_id)
        if result.get("outcome") == "cancelled":
            cancel.set()
        self._check_stop()
        return result

    async def run_trials(self, entry_id: int, findings: list[dict], generated: list[dict] | None = None,
                         deep: bool = False, repairs: list | None = None, symptom: str = "",
                         protons: bool = True) -> list[dict]:
        """“Try fixes for me”: test candidate setups one after another (each in a throw-away prefix).
        ``deep`` (“Try everything”): many more setups; stops at the first one that keeps the game running."""
        await self.core._need_all_parts(entry_id, "Diagnose works")
        async with self._testing(entry_id):
            with self._watching_longer(entry_id):
                try:
                    return await self._run_trials(entry_id, findings, generated, deep, repairs, symptom, protons)
                except RepairStopped:
                    return []

    async def _run_trials(self, entry_id: int, findings: list[dict], generated: list[dict] | None, deep: bool,
                          repairs: list | None, symptom: str, protons: bool) -> list[dict]:
        self._stops_with_the_app()
        if self.library.is_running(entry_id):
            raise SourceError("Stop the game first.")
        from ezgd.library.repairs import launch_settings
        entry = self.library.get(entry_id)
        if self._attempt:
            self._pattern = repair_planner.pattern(entry, symptom, findings)
            if self._pattern and generated:
                rows = repair_reports.load(self._attempts_path())
                generated = repair_planner.rank_generated(generated, rows, self._pattern)
        with self._watching(symptom):
            cands = self.library.trial_candidates(entry_id, findings, generated, deep=deep, protons=protons)
        profile_key = repair_state.digest([repair_state.build(entry), symptom])
        profile, title = repair_planner.prior_setup(repair_state.read(self._state_file(entry_id, "profiles")),
                                                    profile_key, findings, entry, symptom)
        if profile and isinstance(profile.get("settings"), dict) and profile["settings"] != launch_settings(entry):
            settings = {k: v for k, v in profile["settings"].items() if k in ("compat", "launch_args", "proton_version")}
            cands = [cand for cand in cands if cand["overrides"] != settings]
            version = settings.get("proton_version")
            if not version or any(p.name == version for p in self.library.protons()):
                cands.insert(1, {"label": title, "overrides": settings,
                                 "why": "You confirmed these settings. Retesting on the current installation."})
        found: list = [] if repairs is None else repairs
        for cand in cands:
            for finding in findings:
                fx = finding.get("fix") or {}
                if fx.get("label") and fx["label"] != "Apply" and cand["label"].startswith(fx["label"]):
                    cand["why"] = finding.get("explanation") or finding["title"]
                    break
        # stop at the first setup that works: the rest would only make you wait
        with self._watching(symptom):
            results = await self._run_candidates(entry_id, cands, stop_on_success=True, repairs=found,
                                                 symptom=symptom)
        if found and repairs is None:              # the UI offers them (they change the real prefix: not tested)
            self.emit("trial_repairs", {"id": entry_id, "findings": found})
        return results

    MAX_ADAPTIVE = 4                     # setups added from what the test runs revealed

    def _key(self, overrides: dict) -> str:
        return repr(sorted((k, repr(v)) for k, v in (overrides or {}).items()))

    async def _learn_from_trial(self, entry_id: int, n: int, symptom: str = "") -> tuple[list[dict], list[dict]]:
        """Analyse test run ``n``'s detailed log: (new setups worth testing, repairs to make in the real prefix)."""
        ev = self.library.trial_evidence.get(entry_id, {}).get(n)
        if not ev:
            return [], []
        try:
            d = await asyncio.to_thread(self.library.diagnose, entry_id, None, False, symptom, None, None, None, ev)
        except Exception as exc:
            log.info("analysing trial %s failed: %s", n, exc)
            return [], []
        strong = [f for f in d["findings"] if f.get("fix") and f["confidence"] >= 0.6
                  and not f["key"].startswith(("exit:", "regression"))]
        cands = [c for c in self.library.trial_candidates(entry_id, strong, []) if c["overrides"]]
        repairs = [f for f in strong if f["fix"]["kind"] in ("winetricks", "apply_archive", "repair_files")]
        return cands, repairs

    async def investigate(self, entry_id: int, symptom: str = "") -> dict:
        """The assistant runs the game once itself — current setup, a throw-away copy of the prefix, Wine's detailed
        logging — and analyses that run (no need to do a diagnostic launch by hand)."""
        if self.library.is_running(entry_id):
            raise SourceError("Stop the game first.")
        await self.core._need_all_parts(entry_id, "Diagnose works")
        async with self._testing(entry_id):
            try:
                return await self._investigate_once(entry_id, symptom)
            except RepairStopped:
                raise SourceError("Investigation stopped.") from None

    async def _investigate_once(self, entry_id, symptom):
        cand = {"label": "Current setup", "overrides": {}}
        self.emit("trial", {"id": entry_id, "index": 1, "total": 1, "label": "Test run with detailed logging",
                            "status": "running"})
        with self._watching(symptom):
            r = await self._test_setup(entry_id, cand, 1, self._trial_cancel)
        self.emit("trial", {"id": entry_id, "index": 1, "total": 1, "label": "Test run with detailed logging",
                            "status": "done", "result": r})
        ev = self.library.trial_evidence.get(entry_id, {}).get(1)
        if r["outcome"] == "ran":
            ev = {**(ev or {}), "exit_code": None, "seconds": r.get("seconds")}
        d = await self.diagnose_game(entry_id, symptom, evidence=ev)
        d["investigation"] = r
        return d

    async def _run_candidates(self, entry_id: int, cands: list[dict], first: int = 1,
                              stop_on_success: bool = False, adaptive: bool = True,
                              repairs: list | None = None, symptom: str = "") -> list[dict]:
        """Test the setups one by one. ``adaptive``: a failed test's detailed log is analysed at once — a cause it
        reveals becomes the next setup tested (and repairs for the real prefix are collected in ``repairs``)."""
        from ezgd.library.repairs import candidate, changes_setup, passed
        results = []
        cands = list(cands)
        if getattr(self, "_attempt", None) and self._past_failures:
            # Retry old failures last. A changed dependency can make them viable again.
            def failed_before(cand):
                return bool(cand["overrides"]) and repair_state.digest(cand["overrides"]) in self._past_failures
            cands.sort(key=failed_before)
            for cand in cands:
                if failed_before(cand):
                    cand["why"] = "This failed on the same setup recently. Retrying after untried options."
        queued = {self._key(c["overrides"]) for c in cands}
        added = 0
        stalled = {}
        total = first - 1 + len(cands)
        n = first - 1
        while cands:
            cand = cands.pop(0)
            family = repair_planner.strategy(cand)
            if (family and getattr(self, "_attempt", None) and self._mode not in ("deep", "super_deep")
                    and stalled.get(family, (None, 0))[1] >= 3 and not cand.get("adaptive")):
                self._repair_steps.append(f"Skipped {cand['label']} after three matching failures. Deep retries it.")
                continue
            if (getattr(self, "_attempt", None) and self._resume_count and cand["overrides"]
                    and repair_state.digest(cand["overrides"]) in self._resume_failed):
                continue
            if cand["overrides"] and stop_on_success and not changes_setup(
                    self.library.get(entry_id), cand["overrides"]):
                continue
            n += 1
            if self._trial_cancel.is_set():
                break
            self.emit("trial", {"id": entry_id, "index": n, "total": total, "label": cand["label"],
                                "status": "running"})
            r = await self._test_setup(entry_id, cand, n, self._trial_cancel)
            failure = repair_planner.failure(r)
            last, count = stalled.get(family, (None, 0))
            stalled[family] = failure, (count + 1 if last == failure else 1) if failure else 0
            r["gen_id"] = cand.get("gen_id")
            r["adaptive"] = bool(cand.get("adaptive"))
            r["generated"] = bool(cand.get("generated"))
            r["combined"] = bool(cand.get("combined"))
            results.append(r)
            self.emit("trial", {"id": entry_id, "index": n, "total": total, "label": cand["label"],
                                "status": "done", "result": r})
            # the baseline (index 1, no overrides) "running" says nothing about a fix; a later one is the answer
            if stop_on_success and candidate(r) and not self._trial_cancel.is_set():
                n += 1
                total += 1
                check = dict(cand, label=f"{cand['label']} (second check)")
                again = await self._test_setup(entry_id, check, n, self._trial_cancel)
                r["confirmation"] = again
                if passed(again) and not self._trial_cancel.is_set():
                    r["confirmed"] = True
                    break
                r.update(rejected=True, detail=f"Second check failed — {again['detail']}")
                self.emit("trial", {"id": entry_id, "index": n - 1, "total": total, "label": cand["label"],
                                    "status": "done", "result": r})
                r = again
            if adaptive and r["outcome"] in ("crashed", "exited") and added < self.MAX_ADAPTIVE:
                new, fixes = await self._learn_from_trial(entry_id, n, symptom)
                at = 0
                for c in new:
                    k = self._key(c["overrides"])
                    if k not in queued and added < self.MAX_ADAPTIVE:
                        queued.add(k)
                        added += 1
                        c = {**c, "label": f"{c['label']} (found in test {n})", "adaptive": True}
                        cands.insert(at, c)                   # what the evidence says goes next
                        at += 1
                        total += 1
                if repairs is not None:
                    for f in fixes:
                        if all(f["fix"] != x["fix"] for x in repairs):
                            repairs.append(f)
        log.info("trials for entry %s: %s", entry_id, "; ".join(f"{r['label']}={r['outcome']}" for r in results))
        return results

    async def cancel_trials(self) -> None:
        ev = getattr(self, "_trial_cancel", None)
        if ev is not None:
            ev.set()
        if self._testing_task:
            await self.core.brain.cancel()

    def _protect_saves(self, entry_id):
        from ezgd.library import saves
        if saves.users_dir(self.library.prefix_dir(entry_id)).is_dir():
            self.library.backup_saves(entry_id, "before-fix", quiet=False)

    def _journal(self, entry_id):
        return getattr(self, "_config_undo", {}).get(entry_id, (None, {}))[1]

    async def apply_trial(self, entry_id: int, overrides: dict, gen_id: str | None = None,
                          problems: list[str] | None = None) -> str:
        """Make a tested setup the game's real one (config edits get a backup); remember generated fixes that worked."""
        from ezgd.library import fixgen
        from ezgd.library.diagnose import engine_of
        changes = {k: v for k, v in overrides.items() if k in ("compat", "launch_args", "proton_version")}
        edits = overrides.get("edits") or []
        exe = overrides.get("executable")
        verbs = overrides.get("winetricks") or []
        regs = overrides.get("registry") or []
        if not repairs.changes_setup(self.library.get(entry_id), overrides):
            return "That is already the current setup."
        self._check_stop()
        if self.library.is_running(entry_id):
            raise SourceError("Close the game before applying this setup.")
        for edit in edits:
            if edit.get("kind") == "clean_ini":
                prefix = self.library.prefix_dir(entry_id).resolve()
                if not Path(edit["path"]).resolve().is_relative_to(prefix):
                    raise SourceError("The settings file is outside this game's prefix.")
        if regs or verbs:
            await asyncio.to_thread(self._protect_saves, entry_id)
            self._check_stop()
            if changes.get("proton_version"):
                await asyncio.to_thread(self.library.ensure_prefix_for, self.library.get(entry_id),
                                        changes["proton_version"])
                self._check_stop()
        if regs:                                   # the release's .reg files helped in the test: into the real prefix
            await asyncio.to_thread(self.library.import_reg, entry_id, self.library.prefix_dir(entry_id), regs,
                                    overrides.get("proton_version"))
        if verbs:                                  # it worked in the test copy: now into the real prefix
            self._check_stop()
            options = {"proton_name": changes["proton_version"]} if changes.get("proton_version") else {}
            code = await asyncio.to_thread(self.library.run_winetricks, entry_id, verbs, True, **options)
            if code != 0:
                raise SourceError(f"Installing {' '.join(verbs)} failed: "
                                  + self.library._winetricks_failure(entry_id, " ".join(verbs)))
        self._check_stop()
        originals = await asyncio.to_thread(repairs.snapshot, edits) if edits else {}
        self._check_stop()
        backups = await asyncio.to_thread(fixgen.backup_and_apply, edits) if edits else []
        repairs.track(self._journal(entry_id), originals)
        if changes:
            self.library.update(entry_id, **changes)
        if exe and exe != self.library.get(entry_id).executable:
            self.library.set_executable(entry_id, exe)
        self.core.play._expect_followup(entry_id, "the setup from the test", self.core.play._override_keys(overrides))
        if self._attempt:
            await self._checkpoint_changes(entry_id)
        e = self.library.get(entry_id)
        if self._attempt:
            self._winning_generator = gen_id or ""
            if gen_id and not self._pattern:
                self._pattern = repair_planner.pattern(self.library.get(entry_id), self._attempt_symptom,
                                                       self._first_diagnosis.get("findings") or [])
            self._trial_setup = repair_state.digest(overrides)
        if gen_id and problems and not self._attempt:
            exe = Path(e.executable) if e.executable else None
            await asyncio.to_thread(fixgen.remember, self.library.learned_path,
                                    engine=engine_of(exe) if exe else None, problems=problems, gen_id=gen_id,
                                    title=e.title)
        msg = "Saved — Play now uses the setup that worked in the test."
        if backups:
            msg += " The original config file was kept as " + ", ".join(Path(b).name for b in backups) + "."
        return msg

    async def integrity_report(self, entry_id: int):
        from ezgd.installation import integrity
        recs = self.core._extraction_records(entry_id)
        if not recs:
            return None
        pw = await self.core.entry_password(entry_id)
        report = await asyncio.to_thread(integrity.check, recs, pw, self.settings.settings.unrar_tool or None)
        if report.issues:
            protected = await asyncio.to_thread(script_repair.protected_paths, self.paths.data, self.library.get(entry_id))
            disabled = repair_state.read(self._state_file(entry_id, "disabled-mods"))
            if disabled.get("names"):
                root = Path(self.library.get(entry_id).install_path)
                report.issues = [i for i in report.issues if not any(
                    (Path(i.dest) / i.rel).is_relative_to(root / name) for name in disabled["names"])]
            report.issues = [i for i in report.issues if i.kind != "damaged"
                             or (Path(i.dest) / i.rel).resolve() not in protected]
        return report

    async def diagnose_game(self, entry_id: int, symptom: str = "", evidence: dict | None = None) -> dict:
        await self.core._need_all_parts(entry_id, "Diagnose works")
        e = self.library.get(entry_id)
        pdb = None if IS_WINDOWS else await self.core.protondb_summary(e.steam_app_id)
        rep = await self.integrity_report(entry_id)
        recs = self.core._extraction_records(entry_id)
        dest = recs[0]["dest"] if recs else None
        from ezgd.library import protondb
        community = None
        if not IS_WINDOWS:
            community = await asyncio.to_thread(protondb.for_game, self.core._protondb_index(), e.steam_app_id)
        d = await asyncio.to_thread(self.library.diagnose, entry_id, pdb, True, symptom,
                                    rep.to_dict() if rep else None, dest, community, evidence)
        try:
            findings = d.get("findings") or []
            if getattr(self, "_attempt", None) and getattr(self, "_mode", "") != "super_deep":
                findings[:] = [f for f in findings if (f.get("fix") or {}).get("kind") != "script_patch"]
            if not getattr(self, "_attempt", None):
                # Retain only the bounded trial log tails behind the current preview.
                captured = None
                if evidence and any((f.get("fix") or {}).get("kind") == "script_patch" for f in findings):
                    captured = {k: (evidence.get(k) or "")[-96000:] for k in ("text", "extra")}
                self._script_evidence = (entry_id, captured)
            previous = findings[0] if findings else None
            self.core.play._apply_learning(e, findings)
            if previous and findings[0] is not previous:
                d["summary"] = d["summary"].replace(previous["title"], findings[0]["title"])
                for step in d.get("reasoning", []):
                    if step["kind"] in ("next", "cause"):
                        step["text"] = findings[0]["explanation"]
            if not evidence and not getattr(self, "_attempt", None):
                d["history"] = self.repair_history(entry_id)
                if script_repair.SUPER_DEEP_READY:
                    from ezgd.library import advanced
                    latest = next((row for row in reversed(d["history"]["recent"]) if row.get("environment")), None)
                    if latest:
                        now = await asyncio.to_thread(advanced.environment, self.library, e)
                        changed = advanced.drift(latest["environment"], now)
                        if changed:
                            unfinished = self._state_file(entry_id, "investigation").is_file()
                            action = ("Super Deep will reconsider earlier tests on the next check." if unfinished
                                      else "Run Super Deep again to retest the previous repair.")
                            d["facts"].insert(0, "Changed since the last Super Deep check · " +
                                              ", ".join(changed) + ". " + action)
                watch = self.core.play._play_checks.get(entry_id)
                d["watching"] = watch is not None and watch.start is None
                played = repair_state.read(self._state_file(entry_id, "played"))
                if played:
                    d["played"] = played
                    d["facts"].insert(0, gameplay.describe(played))
        except Exception:                          # learning is a hint; never break the diagnosis
            log.exception("applying learned fix outcomes failed")
        if not IS_WINDOWS and symptom == "controller":
            from ezgd.library import controller_log
            try:
                state = await asyncio.to_thread(self.library.controller_status, entry_id)
                d["controller"] = controller_log.game_diagnosis(state)
                d["controller_events"] = [event for _, event, _ in state["events"][-16:]]
            except Exception:
                log.exception("controller check failed")
                d["controller"] = ["Controller check unavailable. Open controller diagnostics to retry."]
        ge = {} if IS_WINDOWS else await self.core.ge_proton_status()
        if ge.get("newer_available"):
            d["facts"].append(f"Newer GE-Proton available: {ge['latest']}"
                              + (f" (you have {ge['newest_installed']})" if ge.get("newest_installed") else ""))
        d["ge"] = ge
        return d

    # fixes "Fix my game" applies on its own: strong evidence, reversible or additive, no admin rights, no download
    AUTO_FIX_KINDS = ("asset_case", "repair_prefix", "repair_files", "write_file", "edit", "copy_files", "copy_folder", "apply_archive",
                      "set_executable", "winetricks", "enable_fix", "launch_args", "restore_setup", "set_overrides",
                      "separate_prefix")
    AUTO_FIX_CONFIDENCE = 0.7

    def _attempts_path(self):
        return self.paths.data / "repair_attempts.json"

    def _state_file(self, entry_id, kind):
        return self.paths.data / "diagnosis" / f"{kind}-{int(entry_id)}.json"

    async def game_repair_history(self, entry_id):
        return self.repair_history(entry_id)

    def repair_history(self, entry_id):
        rows = repair_reports.load(self._attempts_path())
        mine = [row for row in rows if row.get("entry") == entry_id]
        played = repair_state.read(self._state_file(entry_id, "played"))
        for row in mine[-20:]:
            if isinstance(row.get("player"), bool):
                answer = "worked" if row["player"] else "still broken"
                row["report"] = row.get("report", "") + "\nPlayer feedback · " + answer
            if played and row.get("id") == played.get("attempt"):
                row["report"] = row.get("report", "") + "\n" + repair_reports.play_summary(played)
                row["play_note"] = gameplay.describe(played)
        return {"recent": mine[-20:], "statistics": repair_reports.statistics(rows),
                "benchmark": repair_reports.benchmark(rows) if script_repair.SUPER_DEEP_READY else None,
                "script_undo": bool(script_repair.backups(self.paths.data, entry_id)),
                "mod_undo": self._state_file(entry_id, "disabled-mods").is_file(),
                "undo": self._state_file(entry_id, "undo").is_file()}

    def _save_attempt(self, entry_id, symptom, result):
        rows = repair_reports.load(self._attempts_path())
        change = result.get("kept") or " · ".join(result.get("applied") or [])
        pending = self.core.play._followups().get(str(entry_id), {})
        keys = pending.get("keys", []) if pending.get("attempt") == self._attempt else []
        failed = [repair_state.digest(run["overrides"]) for run in self._trial_log
                  if run.get("overrides") and run.get("comparable", True)
                  and (run.get("rejected") or run.get("outcome") in ("crashed", "exited", "symptom"))]
        entry = self.library.get(entry_id)
        handoff = dict(self._case_info)
        if self._mode == "deep":
            handoff.update(trial_context=self._trial_context,
                           deep_trials=deep_history.trial_results(self._trial_log, symptom, self._deep_observations))
        elif self._mode == "super_deep":
            handoff["code_repair"] = (result.get("analysis") or {}).get("code_repair")
            handoff["skipped_deep"] = (result.get("analysis") or {}).get("skipped_deep", 0)
        rows.append({**handoff, "protected": bool(result.get("protected")),
                     "setup": repair_state.digest(repairs.launch_settings(entry)), "build": repair_state.build(entry),
                     "pattern": self._pattern, "generator": self._winning_generator,
                     "trial_setup": getattr(self, "_trial_setup", ""),
                     "mode": result.get("mode", "standard"),
                     "steam_verify": result.get("steam_verify", False),
                     "api_blockers": (result.get("analysis") or {}).get("api_blockers", []),
                     "menu_verified": bool(result.get("checked") == "repeated menu checks"),
                     "recipe": result.get("recipe"),
                     "game_profile": (result.get("analysis") or {}).get("game_profile"),
                     "environment": (result.get("analysis") or {}).get("environment"),
                     "scope": result.get("scope"),
                     "binary": result.get("binary"), "hardware": result.get("hardware"),
                     "context": self._initial_context, "failed": failed[-64:], "id": self._attempt,
                     "entry": entry_id, "at": time.time(), "symptom": symptom,
                     "started": self._repair_before.get("at", time.time()),
                     "status": result["status"], "change": change[:500], "keys": keys,
                     "verify_play": result.get("verify_play", False),
                     "report": result.get("share", "")[:12000]})
        _save_json(self._attempts_path(), rows[-2000:])

    def _update_attempt(self, attempt, field, worked):
        if not attempt:
            return
        rows = repair_reports.load(self._attempts_path())
        row = next((r for r in reversed(rows) if r.get("id") == attempt), None)
        if row and (field in ("player", "confirmed_setup", "rolled_back", "observed_issues", "play_verified")
                    or "player" not in row):
            row[field] = worked
            _save_json(self._attempts_path(), rows)

    def fix_stats(self) -> dict:
        recs = repair_reports.load(self.core.play._outcomes_path())
        latest = {}
        legacy = {}
        for r in recs:
            title = r.get("game", "")
            if r.get("entry") is None:
                legacy[title] = bool(r.get("worked"))
            else:
                legacy.pop(title, None)
                latest[r["entry"]] = bool(r.get("worked"))
        latest.update(legacy)
        # Include games that reached a verdict but never generated a positive follow-up.
        for attempt in repair_reports.load(self._attempts_path()):
            if attempt.get("entry") is not None and attempt.get("status") in ("not_fixed", "fixed", "changed", "trying"):
                latest.setdefault(attempt["entry"], False)
        n, ok = len(latest), sum(latest.values())
        return {"games": n, "fixed": ok, "rate": round(100 * ok / n) if n else None}

    async def record_outcome(self, entry_id: int, worked: bool, actions: list[str] | None = None,
                             attempt: str | None = None) -> dict:
        e = self.library.get(entry_id)
        p = self.core.play._outcomes_path()
        try:
            recs = json.loads(p.read_text("utf-8"))
        except (OSError, ValueError):
            recs = []
        rec = {"game": e.title, "worked": worked, "actions": actions or [], "at": time.time(),
               **self.core.play._outcome_context(e)}
        pending = self.core.play._followups()
        follow = pending.get(str(entry_id), {})
        attempt = attempt or follow.get("attempt")
        if attempt:
            recent = self.repair_history(entry_id)["recent"]
            if not recent or recent[-1].get("id") != attempt or follow.get("attempt", attempt) != attempt:
                raise SourceError("This repair has been superseded. Open the latest repair history.")
            self._update_attempt(attempt, "confirmed_setup", self.core.play._matches_repair(entry_id, attempt))
            self._update_attempt(attempt, "player", worked)
            if (recent[-1].get("recipe") and self.core.play._matches_repair(entry_id, attempt)
                    and script_repair.SUPER_DEEP_READY):
                from ezgd.library import advanced
                try:
                    await asyncio.to_thread(advanced.record_recipe, self.paths.data, recent[-1], worked)
                except OSError:
                    log.warning("Could not save the local Super Deep recipe.")
            rec.update(attempt=attempt, symptom=recent[-1].get("symptom", ""))
            if not follow:
                follow = recent[-1]
        if (attempt and not worked and recent[-1].get("code_repair") and self.library.is_running(entry_id)):
            pending[str(entry_id)] = {"undo_code": attempt, "attempt": attempt, "at": time.time()}
        else:
            pending.pop(str(entry_id), None)
        keys = follow.get("keys")
        if keys:
            rec["keys"] = keys
        recs.append(rec)
        p.parent.mkdir(parents=True, exist_ok=True)
        _save_json(p, recs[-2000:])
        self.core.play._write_followups(pending)
        if attempt and recent[-1].get("build") == repair_state.build(e):
            path = self._state_file(entry_id, "profiles")
            profiles = repair_state.read(path)
            key = repair_state.digest([recent[-1]["build"], recent[-1].get("symptom")])
            if worked and recent[-1].get("setup") == repair_state.digest(repairs.launch_settings(e)):
                profiles[key] = {"settings": repairs.launch_settings(e), "at": time.time(), "attempt": attempt,
                                 "install": e.added_at, "symptom": recent[-1].get("symptom")}
            elif not worked and profiles.get(key, {}).get("attempt") == attempt:
                del profiles[key]
            try:
                repair_state.write(path, dict(sorted(profiles.items(), key=lambda item: item[1]["at"])[-24:]))
            except OSError:
                log.exception("could not store verified launch profile")
        if attempt and (worked or recent[-1].get("scope")) and self.core.play._matches_repair(entry_id, attempt):
            self.core.sharing.publish_soon()
        if not worked and attempt:
            from ezgd.library import tracer
            tracer.forget(self.core._memory_path(), e.title, float(recent[-1].get("started", recent[-1]["at"])))
            if recent[-1].get("code_repair"):
                await self.core.play._rollback_failed_start(entry_id, attempt)
        log.info("fix outcome for %s: %s", e.title, "worked" if worked else "did not work")
        return self.fix_stats()

    async def _resume_diagnosis(self):
        """Resume a confirmed investigation only on the same install and launch configuration."""
        path = self.paths.data / "diagnosis" / "interrupted.json"
        saved = repair_state.read(path)
        if not saved:
            return
        try:
            eid = int(saved["entry"])
            entry = self.library.get(eid)
            if time.time() - saved["at"] > 86400 or saved["context"] != repair_state.context(entry, saved["symptom"]):
                path.unlink(missing_ok=True)
                return
            if self.library.is_running(eid) or self._testing_task or self.library.closing:
                return
            if saved.get("resumes", 0) >= 1:
                self.emit("notify", ("Diagnosis interrupted again", "Open Diagnose to retry manually."))
                return
            self.emit("notify", ("Resuming diagnosis", entry.title))
            result = await self.fix_my_game(eid, saved["symptom"], mode=saved.get("mode", "standard"), resume=saved)
            self.emit("notify", ("Diagnosis finished", repair_reports.STATES.get(result["status"], "Check history")))
        except (SourceError, LibraryError, OSError, ValueError, TypeError, KeyError):
            log.exception("Unable to resume diagnosis")

    async def _checkpoint_changes(self, entry_id):
        if not self._checkpoint_enabled or not self._repair_before:
            return
        entry = self.library.get(entry_id)
        before = dict(self._repair_before, after=repairs.launch_settings(entry))
        try:
            await asyncio.to_thread(repair_state.save_undo, self._state_file(entry_id, "undo"),
                                    entry, before, self._journal(entry_id))
        except OSError:
            self._repair_failures.append("Could not persist a settings backup.")
        self._repair_context = repair_state.context(entry, self._attempt_symptom)
        if self._mode == "deep":
            # Distinguish trials before and after a real change within one investigation.
            self._refresh_trials = True
        self._resume_failed.clear()
        self._checkpoint(entry_id)

    def _checkpoint(self, entry_id):
        if not self._checkpoint_enabled:
            return
        try:
            repair_state.write(self.paths.data / "diagnosis" / "interrupted.json",
                               {"entry": entry_id, "at": time.time(), "context": self._repair_context,
                                "symptom": self._attempt_symptom, "mode": self._mode,
                                "resumes": self._resume_count, "failed": sorted(self._resume_failed)})
        except OSError:
            self._checkpoint_enabled = False
            self._repair_failures.append("Could not save progress for restart.")

    async def fix_my_game(self, entry_id: int, symptom: str = "", test: bool = True,
                          background: bool = False, mode: str = "standard", resume: dict | None = None,
                          menu_choice: str = "") -> dict:
        """One button: check, repair what has strong evidence, test setups, and give one answer.
        ``background``: the new-game check runs it (a press of the button stops that check first)."""
        if IS_WINDOWS:
            if mode == "super_deep":
                raise SourceError("Super Deep requires Linux isolation. Use Windows Diagnose.")
            test = False
        if mode == "super_deep":
            self._require_super_deep()
            self.core.brain.require()
        elif mode not in ("quick", "standard", "deep"):
            raise SourceError("Unknown diagnosis mode.")
        await self.core._need_all_parts(entry_id, "Diagnose works")
        async with self._testing(entry_id):
            with self._watching(symptom), self._watching_longer(entry_id):
                self._attempt = secrets.token_hex(10)
                self._mode = mode
                self._menu_choice = menu_choice if mode == "super_deep" else ""
                self._resume_count = 1 if resume else 0
                self._resume_failed = set((resume or {}).get("failed", []))
                self._checkpoint_enabled = test and not background and mode != "super_deep"
                self._attempt_symptom = symptom
                self._repair_context = await asyncio.to_thread(
                    repair_state.context, self.library.get(entry_id), symptom)
                self._initial_context = self._repair_context
                self._trial_context = None
                self._case_info = {"tested": test}
                self._case_info.update(case_build=repair_state.build(self.library.get(entry_id)),
                                       case_hardware=await asyncio.to_thread(deep_history.case_hardware))
                recent = self.repair_history(entry_id)["recent"]
                self._past_failures = {key for row in recent
                                       if row.get("context") == self._repair_context
                                       and time.time() - row["at"] < 7 * 86400 for key in row.get("failed", [])}
                self._past_failures.update(row["trial_setup"] for row in recent
                                           if row.get("trial_setup") and row.get("context") == self._repair_context
                                           and time.time() - row["at"] < 7 * 86400
                                           and row.get("player", row.get("automatic")) is False)
                self._first_diagnosis = {}
                self._repair_steps = []
                self._repair_before = {}
                self._repair_applied = []
                self._tried_actions = set()
                self._winning_generator = ""
                self._trial_setup = ""
                self._pattern = ""
                self._repair_failures = []
                if self.library.is_running(entry_id):
                    raise SourceError("Stop the game first.")
                self._checkpoint(entry_id)
                try:
                    result = await self._fix_my_game(entry_id, symptom, test, background)
                    self._check_stop()
                except ProtectionStopped as exc:
                    result = dict(status="not_fixed", reason=str(exc), protected=True, kept=None,
                                  applied=self._repair_applied, before=self._repair_before)
                except QuickCheckComplete:
                    result = dict(status="changed" if self._repair_applied else "not_fixed", kept=None,
                                  applied=self._repair_applied, before=self._repair_before,
                                  reason="Quick check completed four tests. Try Standard for more setups.")
                except RepairStopped:
                    result = dict(status="cancelled", reason="Stopped by you.", kept=None,
                                  applied=self._repair_applied, before=self._repair_before)
                except (OSError, SourceError, LibraryError) as exc:
                    if not self._repair_before:
                        raise
                    self._repair_failures.append(str(exc))
                    result = dict(status="error", reason="The check could not finish.", kept=None,
                                  applied=self._repair_applied, before=self._repair_before)
                symptom = self._attempt_symptom
                if self._checkpoint_enabled and not self.library.closing:
                    try:
                        (self.paths.data / "diagnosis" / "interrupted.json").unlink(missing_ok=True)
                    except OSError:
                        self._repair_failures.append("Could not clear the restart checkpoint.")
                if result.get("before"):
                    result["before"]["after"] = repairs.launch_settings(self.library.get(entry_id))
                    if result["status"] == "trying":
                        pending = self.core.play._followups()
                        if pending.get(str(entry_id), {}).get("attempt") == self._attempt:
                            pending[str(entry_id)]["before"] = result["before"]
                            self.core.play._write_followups(pending)
                unavailable = any((run.get("probe") or {}).get("cause") in
                                  {"none-connected", "unavailable", "steam-off", "firewall"}
                                  for run in result.get("trials", []))
                if (not unavailable and symptom in ("controller", "online", "load_save")
                        and result["status"] in ("fixed", "seen")):
                    # Opening a device or socket cannot prove that the game accepted input or joined a match.
                    if result["status"] == "fixed":
                        result["status"] = "trying"
                    else:
                        result["verify_play"] = True
                    prompt = ("Move in the game with your controller. Did the game respond after reconnecting?"
                              if symptom == "controller" else "Join a match with a friend. Did the connection work?")
                    if symptom == "load_save":
                        prompt = "Try loading the affected save during play. Keep a backup of the original slot."
                    result["reason"] = (result.get("reason", "") + " " + prompt).strip()
                result.update(failures=self._repair_failures, attempt=self._attempt, symptom=symptom, mode=mode,
                              steps=self._repair_steps, runs=self._trial_log)
                result["confidence"] = repair_planner.confidence(result, self._trial_log)
                result["share"] = repair_reports.share_text(getattr(self, "_first_diagnosis", {}), result,
                                                           self._trial_log)
                if result.get("before"):
                    try:
                        await asyncio.to_thread(repair_state.save_undo, self._state_file(entry_id, "undo"),
                                                self.library.get(entry_id), result["before"], self._journal(entry_id))
                    except OSError:
                        result["failures"].append("Could not save Undo for the next app session.")
                try:
                    if mode == "super_deep" and result.get("analysis"):
                        from ezgd.library import advanced
                        result["analysis"]["environment"] = await asyncio.to_thread(
                            advanced.environment, self.library, self.library.get(entry_id))
                        repair_state.write(self._state_file(entry_id, "super-deep"),
                                           {"attempt": self._attempt, "analysis": result["analysis"]})
                    self._save_attempt(entry_id, symptom, result)
                    if test and not result.get("protected") and result["status"] not in ("cancelled", "error"):
                        repair_state.write(self._state_file(entry_id, "watch"),
                                           {"attempt": self._attempt, "symptom": symptom, "at": time.time(),
                                            "advanced": mode == "super_deep",
                                            "steam_verify": bool(result.get("steam_verify")),
                                            "previous_crash": "crash" in repair_state.read(
                                                self._state_file(entry_id, "played")).get("issues", []),
                                            "build": repair_state.build(self.library.get(entry_id)),
                                            "setup": repair_state.digest(repairs.launch_settings(self.library.get(entry_id)))})
                except OSError:
                    result.pop("attempt", None)
                    result["failures"].append("Could not save repair history. Check free space.")
                if self._pending_code is not None:
                    try:
                        if (not result.get("attempt") or result["status"] not in ("fixed", "trying")
                                or not (result.get("analysis") or {}).get("code_repair")):
                            raise ValueError("Incomplete repair tracking")
                        await self._pending_code.publish()
                        self._pending_code = None
                    except (OSError, ValueError, SourceError, LibraryError, RepairStopped) as exc:
                        log.warning("Script publication halted (%s)", type(exc).__name__)
                        if result["status"] in ("fixed", "trying"):
                            result.update(status="error", reason="Could not finish the script repair. Check repair history.")
                        result.update(kept=None, checked=None, verify_play=False)
                        (result.get("analysis") or {}).pop("code_repair", None)
                        (result.get("before") or {}).pop("script_backup", None)
                        result["applied"] = [item for item in result["applied"] if item != "Repaired a Python script"]
                        result["confidence"] = repair_planner.confidence(result, self._trial_log)
                        result["share"] = repair_reports.share_text(self._first_diagnosis, result, self._trial_log)
                return result

    WATCH_MAX = 480                      # the longest a test watches a game that quits at random

    @contextlib.contextmanager
    def _watching_longer(self, entry_id: int):
        """A game whose recent starts quit by themselves later than a test lasts (Wildlands: from 5 s to 4 minutes
        in, at random): every test meanwhile may run past the latest of those times — it still ends as soon as the
        game fails. A 45-second run proved nothing there, and once a lucky run was taken for a fix. (Nested: the
        outer wins.)"""
        from ezgd.library import history
        outer = self.library.trial_watch
        if not outer:
            quits = history.late_quits(history.runs(self.paths.logs / f"game-{entry_id}.log"),
                                       self.library.TRIAL_SECONDS)
            self._late_quits = quits
            if quits:
                self.library.trial_watch = min(self.WATCH_MAX, int(max(quits) * 1.5) + 30)
        try:
            yield
        finally:
            self.library.trial_watch = outer

    def _watch_note(self) -> str:
        """What the longer tests are about, in words ("" when tests are normal)."""
        if not self.library.trial_watch:
            return ""
        when = ", ".join(_duration(x) for x in sorted(set(getattr(self, "_late_quits", None) or []))[:4])
        return (f"its last starts quit by themselves after {when}, so every test watches it up to "
                f"{_duration(self.library.trial_watch)} (and ends as soon as the game fails)")

    @contextlib.contextmanager
    def _watching(self, symptom: str):
        """No sound / controller / runs badly: every test run meanwhile watches for that problem (ezgd.library
        .probes) — a run that keeps going while the problem is still there is no success. (Nested: the outer wins.)"""
        from ezgd.library import probes
        outer = self.library.trial_symptom
        if not outer:
            self.library.trial_symptom = symptom if symptom in probes.PROBED or symptom in ("black_screen", "loading", "freeze", "mods", "settings") else ""
        try:
            yield
        finally:
            self.library.trial_symptom = outer

    @staticmethod
    def _require_super_deep():
        if not script_repair.SUPER_DEEP_READY:
            raise SourceError("Super Deep is still a work in progress.")

    async def _test_script_chain(self, entry_id, step, expected):
        """Reproduce first. Keep the whole chain only after two clean menu checks."""
        self._require_super_deep()
        from ezgd.library.super_deep import Session
        return await Session(self.core, self.library.get(entry_id), step).script_test(expected)

    async def _fix_my_game(self, entry_id: int, symptom: str, test: bool, background: bool) -> dict:
        from ezgd.library import probes
        self._stops_with_the_app()
        e = self.library.get(entry_id)
        if self.library.is_running(entry_id):
            raise SourceError("Stop the game first.")

        progress = [0.0]
        stage_at = {"Checking the game": 0.02, "Investigating": 0.1, "Repairing": 0.2, "Fixing the cause": 0.3,
                    "Testing": 0.55, "Thinking again": 0.85}

        def step(name: str, status: str, detail: str = "", at: float | None = None) -> None:
            if at is not None:
                progress[0] = max(progress[0], at)
            elif status == "running":
                progress[0] = max(progress[0], stage_at.get(name, progress[0]))
            if detail:
                self._repair_steps.append(f"{name} — {detail}")
            self.emit("fixmygame", {"id": entry_id, "step": name, "status": status, "detail": detail,
                                    "progress": round(progress[0], 3)})
        before = self._repair_before = dict(repairs.launch_settings(e), at=time.time())
        self._config_undo[entry_id] = (before["at"], {})
        step("Checking the game", "running", "files, Steam setup, fix archives, logs and your system")
        d = self._first_diagnosis = await self.diagnose_game(entry_id, symptom)
        if IS_WINDOWS:
            step("Checking the game", "done", d["summary"])
            for _ in range(3):
                self._check_stop()
                fixes = [f for f in d["findings"] if (f.get("fix") or {}).get("kind") in
                         {"set_executable", "repair_files", "launch_args"} and f["confidence"] >= 0.7]
                previous = len(self._repair_applied)
                await self._auto_repair(entry_id, fixes, self._repair_applied, step, "Repairing")
                if previous == len(self._repair_applied):
                    break
                d = await self.diagnose_game(entry_id, symptom)
            reason = "Launch the game to verify the repair." if self._repair_applied else "No automatic change."
            if d["findings"]:
                reason += " " + d["findings"][0]["explanation"]
            return dict(status="changed" if self._repair_applied else "not_fixed", reason=reason,
                        kept=None, applied=self._repair_applied, before=before)
        advanced = self._mode == "super_deep"
        from ezgd.library import anticheat
        if problem := anticheat.blocker(d["findings"]):
            step("Checking the game", "done", problem["title"])
            return dict(status="not_fixed", kept=None, applied=[], before=None, findings=[problem],
                        reason=problem["explanation"], protected=True)
        if advanced and (not test or background or self._resume_count):
            raise SourceError("Run Super Deep manually with testing enabled.")
        step("Checking the game", "done", d["summary"] + (f" — {self._watch_note()}" if self._watch_note() else ""))
        self._check_stop()
        # Repair a missing launch target before trying to collect launch evidence.
        for _ in range(2):
            if e.executable and Path(e.executable).is_file():
                break
            targets = d["findings"]
            if advanced:
                targets = [f for f in targets if (f.get("fix") or {}).get("kind") in
                           ("repair_files", "set_executable")]
            await self._auto_repair(entry_id, targets, self._repair_applied, step, "Repairing")
            e = self.library.get(entry_id)
            d = await self.diagnose_game(entry_id, symptom)
        if not e.executable or not Path(e.executable).is_file():
            return dict(status="not_fixed", kept=None, applied=self._repair_applied, before=before,
                        reason="Could not identify a unique game executable. Choose one in Launch files.")
        self._observed = []
        if advanced:
            played = repair_state.read(self._state_file(entry_id, "played"))
            if played.get("attempt") and await asyncio.to_thread(self.core.play._matches_repair, entry_id, played["attempt"]):
                self._observed = played.get("issues", [])
                if not symptom:
                    from ezgd.library.gameplay import next_symptom
                    symptom = next_symptom(self._observed)
                    if symptom:
                        self._attempt_symptom = symptom
                        self.library.trial_symptom = symptom
                        d = self._first_diagnosis = await self.diagnose_game(entry_id, symptom)
                        step("Checking the game", "done", "Following up on gameplay · " + symptom.replace("_", " "))
        if not symptom and test:
            symptom = repair_planner.symptom_for(d["findings"])
            if symptom:
                self._attempt_symptom = symptom
                step("Checking the game", "done", "Detected " + symptom.replace("_", " "))
        late = self.core.play._late_crash(entry_id, symptom)
        if advanced:
            from ezgd.library.super_deep import Session
            session = Session(self.core, e, step)
            if symptom == "load_save":
                from ezgd.library import crashes
                record = crashes.latest(self.paths.data, entry_id, since=time.time() - 14 * 86400)
                evidence = (crashes.evidence(record) or {}) if record else {}
                if gameplay.failed_loading_save((evidence.get("text") or "") + (evidence.get("extra") or "")):
                    late = record
            session.late = late
            return await session.run(d, symptom, before)
        if late is not None and test:
            # it crashed (or froze) while played, minutes in: a 45-second test cannot show that crash — start from
            # the real one, and let the next play sessions judge the change
            return await self.core._fix_late_crash(entry_id, late, symptom, step, before)
        top = max((f["confidence"] for f in d["findings"] if f.get("fix")), default=0.0)
        seen_ev = None                                 # the investigation's test run (its evidence is kept)
        probed = symptom in probes.PROBED
        if test and (top < 0.6 or probed) and d.get("suggest_diagnostic_run", True):
            # weak evidence: look first (what "Investigate" did) — one start with Wine's detailed logging. For a
            # problem of a running game (sound, controller, speed) always: that run shows the problem itself
            step("Investigating", "running", "starting the game once with detailed logging (about a minute)"
                 + (" — watching for the problem you reported" if probed else ""))
            r = await self._test_setup(entry_id, {"label": "Current setup", "overrides": {}},
                                        1, self._trial_cancel)
            ev = self.library.trial_evidence.get(entry_id, {}).get(1)
            if not symptom:
                symptom = repair_planner.symptom_for([], r)
                if symptom:
                    self.library.trial_symptom = self._attempt_symptom = symptom
                    step("Investigating", "running", "Detected " + symptom.replace("_", " "))
            if ev and (r["outcome"] != "ran" or r.get("stuck")):
                d = await self.diagnose_game(entry_id, symptom, evidence=ev)
                seen_ev = ev
            step("Investigating", "done", r["detail"] + (f" — {d['summary']}" if ev and r["outcome"] != "ran" else ""))
            if probed:
                stop = await self.core._symptom_answer(entry_id, symptom, r)
                if stop is not None:
                    return {"applied": [], "before": before, "findings": d["findings"][:5], **stop}
        applied = self._repair_applied
        step("Repairing", "running")
        for _ in range(3):
            count = len(applied)
            await self._auto_repair(entry_id, d["findings"], applied, step, "Repairing")
            if len(applied) == count:
                break
            # Evidence from an earlier test copy no longer describes the repaired files.
            seen_ev = None
            d = await self.diagnose_game(entry_id, symptom)
            self._check_stop()
        step("Repairing", "done", f"{len(applied)} repair(s)" if applied else "nothing to repair automatically")
        verdict: dict = {"applied": applied, "before": before, "findings": d["findings"][:5]}
        unfixable = next((f for f in d["findings"] if not f["fixable"] and f["confidence"] >= 0.7), None)
        if not test:
            verdict.update(status="changed" if applied else "nothing", kept=None)
            return verdict
        # follow the error: read the run, test the one change the evidence points at (in a throw-away copy), read
        # that run, follow the next error — a fixed list of setups (every Proton…) only once the trail goes cold
        d2 = await self.diagnose_game(entry_id, symptom, evidence=seen_ev)    # findings after the repairs
        rounds: list[dict] = []
        follow = await self.core._follow_errors(entry_id, symptom, seen_ev if not applied else None, step, rounds, applied)
        kept_ov, acted, notes, how = follow["kept"], follow["labels"], follow["notes"], follow["how"]
        if follow["d"].get("findings"):
            d2 = follow["d"]
        verdict["applied"] = applied
        verdict["investigation"] = notes
        verdict["report"] = follow["report"]
        gen_id = next((r.get("gen_id") for r in reversed(rounds) if r.get("gen_id") and r.get("overrides") == kept_ov),
                      None)
        problems = [f["key"] for f in d2["findings"][:3]] + ([f"symptom:{symptom}"] if symptom else [])
        if how == "ran" and not applied and not kept_ov and symptom in ("settings", "mods"):
            # When the baseline already works, isolate each requested change without keeping it.
            keys = ("clean:",) if symptom == "settings" else ("disable:", "mods:", "toggle:no-overlay",
                                                             "toggle:no-mangohud", "toggle:no-gamemode")
            choices = [g for g in d2.get("generated", []) + d2.get("generated_deep", [])
                       if g["gen_id"].startswith(keys) and repairs.changes_setup(e, g["overrides"])]
            if not choices:
                return dict(verdict, status="seen", kept=None,
                            reason="No supported settings files or add-ons were found for this test.")
            step("Testing", "running", "checking the selected changes one at a time")
            runs = await self._run_candidates(entry_id, choices, first=len(rounds) + 1, adaptive=False)
            return dict(verdict, status="seen", kept=None, trials=rounds + runs,
                        reason="The original setup started too. Compare the individual tests in Attempts and reasons.")
        if how == "ran" and not applied and not kept_ov:
            difference = await asyncio.to_thread(self.core._real_start_difference, entry_id, rounds[-1])
            if difference and difference.get("fix"):
                msg = await self.apply_fix(entry_id, *difference["fix"])
                applied.append(f"{difference['title']} — {msg}")
                return dict(verdict, status="changed", kept=None, trials=rounds, reason=difference["text"])
            reason = (difference or {}).get("text") or "The current setup started. No repair was needed in this test."
            return dict(verdict, status="seen", kept=None, trials=rounds, reason=reason)
        if how in ("fixed", "ran"):
            step("Testing", "running", "it ran — checking once more", at=0.9)
            again = await self._test_setup(entry_id,
                                            {"label": "Second check", "overrides": kept_ov}, len(rounds) + 1,
                                            self._trial_cancel, **({"seconds": self.core.PATIENT_SECONDS}
                                            if any(r.get("overrides") == kept_ov and r.get("stuck") for r in rounds)
                                            else {}))
            if repairs.passed(again):
                if kept_ov:
                    await self.apply_trial(entry_id, kept_ov, gen_id, problems)
                    if follow.get("memory"):
                        self.core._remember(*follow["memory"])
                    if follow.get("good"):
                        self.core._save_good_run(entry_id, follow["good"])
                kept = "; ".join(acted) or "; ".join(a.split(" — ")[0] for a in applied) or "the repaired setup"
                verdict.update(status="fixed", kept=kept, trials=rounds + [again])
                if probed:                            # (the probe judged it: not only "it did not crash")
                    verdict["checked"] = again["detail"]
                step("Testing", "done", f"✓ the game kept running after: {kept} (checked twice)", at=1.0)
                return verdict
            step("Testing", "running", f"✗ the second check failed ({again['detail']})")
            for run in rounds:
                if run.get("overrides") == kept_ov:
                    run["rejected"] = True
            rounds.append(again)
        elif how == "partial" and kept_ov:
            # every kept step came true as predicted or took the game further: kept for real, and the setups
            # tested below start from there
            msg = await self.apply_trial(entry_id, kept_ov, gen_id, problems)
            applied.append("Followed the error: " + "; ".join(acted) + " — " + msg)
        self._check_stop()
        # nothing certain left: test setups — other Protons only when the evidence is about Wine/Proton itself
        protons = not acted or any(f["key"].startswith(("proton-lacks", "unimplemented", "exception", "dump",
                                                        "graphics", "wine")) for f in d2["findings"][:3])
        step("Testing", "running", "no single clear cause left — testing setups"
             + ("" if protons else " (not other Protons: the cause is not Proton)"), at=0.6)
        self._check_stop()
        found_repairs: list = []
        generated = list(d2.get("generated") or [])
        deep = self._mode in ("deep", "super_deep")
        if deep:
            generated.extend(d2.get("generated_deep") or [])
        results = rounds + await self.run_trials(entry_id, d2["findings"], generated, repairs=found_repairs,
                                                 symptom=symptom, protons=protons or deep, deep=deep)
        if not any(map(repairs.candidate, results)) and not self._trial_cancel.is_set():
            pairs = self.library.combine_candidates(results)   # some games need two fixes together
            if pairs:
                step("Testing", "running", f"no single fix worked — trying {len(pairs)} combination(s)")
                results += await self._run_candidates(entry_id, pairs, first=len(results) + 1, stop_on_success=True)
            if not any(map(repairs.candidate, results)) and not self._trial_cancel.is_set():
                triples = repair_planner.triples(results)
                if triples:
                    step("Testing", "running", "combining three changes that reached startup milestones")
                    results += await self._run_candidates(entry_id, triples, first=len(results) + 1,
                                                          stop_on_success=True, symptom=symptom)
        if not any(map(repairs.candidate, results)) and not self._trial_cancel.is_set():
            # still nothing: the general fixes the evidence did not point at ("Try everything")
            tried = {repr(sorted((k, repr(v)) for k, v in (r.get("overrides") or {}).items())) for r in results}
            more = [c for c in self.library.trial_candidates(entry_id, d2["findings"], (d2.get("generated") or [])
                                                             + (d2.get("generated_deep") or []), deep=True)
                    if repr(sorted((k, repr(v)) for k, v in c["overrides"].items())) not in tried]
            if more:
                step("Testing", "running", f"trying {len(more)} general fix(es) as well")
                results += await self._run_candidates(entry_id, more, first=len(results) + 1, stop_on_success=True)
        if not any(map(repairs.candidate, results)) and not self._trial_cancel.is_set():
            # second round: the test runs logged Wine's details (DLLs, exceptions) — new evidence to reason over
            ev = self.library.trial_evidence.get(entry_id, {})
            d3 = await self.diagnose_game(entry_id, symptom, evidence=ev[min(ev)] if ev else None)
            known = {(f["fix"]["kind"], f["fix"]["value"]) for f in d["findings"] + d2["findings"] if f.get("fix")}
            new = [f for f in found_repairs + d3["findings"] if f.get("fix") and f["confidence"] >= 0.6
                   and (f["fix"]["kind"], f["fix"]["value"]) not in known and f["fix"]["kind"] in self.AUTO_FIX_KINDS]
            new = [f for i, f in enumerate(new) if all(f["fix"] != g["fix"] for g in new[:i])]
            if new:
                step("Thinking again", "running", "the test runs showed more: " + "; ".join(f["title"] for f in new[:3]))
                n_before = len(applied)
                await self._auto_repair(entry_id, new[:3], applied, step, "Thinking again", threshold=0.6)
                if len(applied) > n_before:
                    base = self.library.trial_candidates(entry_id, d3["findings"], [])[:1]     # the repaired setup
                    results += await self._run_candidates(entry_id, base, first=len(results) + 1)
                step("Thinking again", "done", f"{len(applied) - n_before} more repair(s)")
                verdict["applied"] = applied
        self._check_stop()
        # best first: really got into the game (not stuck at start-up), drew frames, got furthest
        def rank(r: dict):
            return (bool(r.get("stuck")), {True: 0, None: 1, False: 2}[r.get("frames")], -len(r.get("progress") or []))
        good = sorted(filter(repairs.passed, results), key=rank)
        verdict["trials"] = results
        base = results[0] if results and not results[0].get("overrides") else None
        diff = None
        if base is not None and repairs.passed(base):
            # the bare test copy runs, yet the real starts fail: what differs is how the game is really started
            diff = await asyncio.to_thread(self.core._real_start_difference, entry_id, base)
            if diff:
                verdict["difference"] = diff["text"]
                step("Testing", "running", diff["text"])
                if diff.get("fix"):
                    kind, value = diff["fix"]
                    msg = await self.apply_fix(entry_id, kind, value)
                    applied.append(f"{diff['title']} — {msg}")
        # a change must do better than the game's own setup when that ran too — by evidence: an unknown picture is
        # not better than a black one (Wildlands' EMPRESS start is minutes of black: 0.6.3 swapped its working GE for
        # a Proton whose test showed nothing more)
        def evidence(r: dict):
            return (bool(r.get("stuck")), r.get("frames") is not True, -len(r.get("progress") or []))
        current = next((r for r in good if not r["overrides"]), None)
        confirmed = None
        for r in good[:3] + ([current] if current is not None and current not in good[:3] else []):
            if not r["overrides"]:               # (a setup must pass twice before it is kept: one lucky run ≠ fixed)
                confirmed = r
                break
            if current is not None and not evidence(r) < evidence(current):
                continue
            if self._trial_cancel.is_set():
                break
            if r.get("confirmed"):
                confirmed = r
                break
            step("Testing", "running", f"checking “{r['label']}” once more")
            again = await self._test_setup(entry_id,
                                            {"label": f"{r['label']} (second check)", "overrides": r["overrides"]},
                                            len(results) + 1, self._trial_cancel)
            if repairs.passed(again):
                confirmed = r
                break
            step("Testing", "running", f"✗ “{r['label']}” failed the second check ({again['detail']}) — not kept")
        if confirmed is not None and not confirmed["overrides"] and diff and diff.get("fix"):
            return dict(verdict, status="changed", kept=None, reason=diff["text"])
        if confirmed is not None and not confirmed["overrides"]:
            if self.library.trial_watch and not diff:
                reason = (f"The game kept running {_duration(self.library.trial_watch)} in the test with its current "
                          f"setup, twice — but {self._watch_note().split(', so ')[0]}. It quits at random, so the "
                          "tests were lucky, not proof. Play it again: the next quit is read, and Fix my game starts "
                          "from it.")
            else:
                reason = (diff["text"] if diff else "The game runs in the test with its current setup, so the "
                          "problem is not in the launch setup.") + " Start it again; if it still fails, choose what " \
                    "happens under “What goes wrong?” and check again."
            verdict.update(status="not_fixed", kept=None, reason=reason)
            step("Testing", "done", "the current setup ran in the test")
            return verdict
        if confirmed is not None:
            best = confirmed
            if best["overrides"]:
                await self.apply_trial(entry_id, best["overrides"], best.get("gen_id"),
                                       [f["key"] for f in d["findings"][:3]] + ([f"symptom:{symptom}"] if symptom else []))
                if follow["first"] is not None:          # the crash memory learns from the list's finds too
                    from ezgd.library.diagnose import engine_of
                    gen = next((g for g in (d2.get("generated") or []) + (d2.get("generated_deep") or [])
                                if g.get("gen_id") and g["gen_id"] == best.get("gen_id")), None)
                    fixes = [{k: v for k, v in gen.items() if k != "overrides"}] if gen else []
                    self.core._remember(follow["first"], engine_of(Path(e.executable)), e.title, fixes,
                                   best["overrides"], [best["label"]])
            kept = best["label"] if best["overrides"] else diff["title"]
            verdict.update(status="fixed", kept=kept)
            step("Testing", "done", f"✓ {kept} kept the game running (checked twice)" if best["overrides"]
                 else f"✓ {kept}")
        else:
            ge = await self.core.ge_proton_status()
            if ge.get("newer_available"):
                verdict["offer_ge"] = {"tag": ge["latest"], "size": ge["size"]}
            found = (" What the investigation found: " + notes[-1]) if notes else ""
            verdict.update(status="not_fixed", kept=None,
                           reason=((unfixable["title"] + " — " + unfixable["explanation"]) if unfixable else
                                   "None of the setups kept the game running. Run a diagnostic launch and check the "
                                   "findings, or try the game's other release.") + found)
            step("Testing", "done", "✗ no setup kept the game running")
        return verdict

    async def _auto_repair(self, entry_id: int, findings: list[dict], applied: list[str], step, name: str,
                           threshold: float | None = None) -> None:
        """Apply the clear-cut fixes among ``findings`` (strong evidence, a repair the app can do itself)."""
        from ezgd.library import anticheat
        if anticheat.blocker(findings):
            return
        threshold = self.AUTO_FIX_CONFIDENCE if threshold is None else threshold
        for f in sorted(findings, key=lambda row: row.get("key") != "prefix-incomplete"):
            fx = f.get("fix")
            if not fx or fx["kind"] not in self.AUTO_FIX_KINDS or min(
                    f["confidence"], f.get("evidence_score", 1)) < threshold:
                continue
            if getattr(self, "_attempt", None):
                action = (fx["kind"], fx["value"])
                if action in self._tried_actions:
                    continue
                self._tried_actions.add(action)
            try:
                step(name, "running", f"{f['title']} — {f.get('explanation') or 'Matched the diagnostic checks.'}")
                if fx["kind"] == "winetricks":
                    step(name, "running", f"installing {fx['value']} (this can take a few minutes)")
                msg = await self.apply_fix(entry_id, fx["kind"], fx["value"])
                if msg.startswith(("Already set.", "No damaged files", "Restored 0 file", "The prefix already fits")):
                    step(name, "running", msg)
                    continue
                applied.append(f"{f['title']} — {msg}")
                step(name, "running", f"✓ {f['title']}")
                self._check_stop()
                if fx["kind"] in ("repair_prefix", "repair_files", "set_executable"):
                    break  # refresh the other findings after a structural change
            except Exception as exc:                 # one failed repair must not stop the rest
                if isinstance(exc, RepairStopped):
                    raise
                self._repair_failures.append(f"{f['title']} — {exc}")
                log.warning("Repair failed for entry %s: %s", entry_id, exc)
                step(name, "running", f"✗ {f['title']}: {exc}")

    async def export_save_candidate(self, entry_id, attempt, key):
        from ezgd.library import environment_repair
        self._require_super_deep()
        if self.library.is_running(entry_id) or not self.core.play._matches_repair(entry_id, attempt):
            raise SourceError("Stop the game and verify the current save backups again.")
        return await asyncio.to_thread(environment_repair.save_candidates, self.library,
                                       self.library.get(entry_id), recover=key)

    async def change_verified_mods(self, entry_id, attempt=None):
        from ezgd.library import environment_repair
        self._check_stop()
        entry = self.library.get(entry_id)
        report = None
        if attempt is not None:
            self._require_super_deep()
            record = repair_state.read(self._state_file(entry_id, "super-deep"))
            report = record.get("analysis") or {}
            if (record.get("attempt") != attempt or not report.get("conflict")
                    or report.get("build") != repair_state.build(entry) or not self.core.play._matches_repair(entry_id, attempt)):
                raise SourceError("Run the add-on check again before making changes.")
        if self.library.is_running(entry_id):
            raise SourceError("Close the game before changing add-ons.")
        try:
            await asyncio.to_thread(environment_repair.toggle_mods, entry,
                                    self._state_file(entry_id, "disabled-mods"), report)
        except (OSError, ValueError) as exc:
            raise SourceError(str(exc)) from exc
        if report:
            self._update_attempt(attempt, "status", "trying")
            self._update_attempt(attempt, "change", "Disabled verified conflicting add-ons")
            self._update_attempt(attempt, "menu_verified", True)
        else:
            recent = self.repair_history(entry_id)["recent"]
            if recent and recent[-1].get("change") == "Disabled verified conflicting add-ons":
                self._update_attempt(recent[-1]["id"], "rolled_back", True)
        return "Conflicting add-ons disabled. Repair history can restore them." if report else "Add-ons restored."

    async def undo_last_repair(self, entry_id):
        self._check_stop()
        path = self._state_file(entry_id, "undo")
        try:
            before, journal, skipped = await asyncio.to_thread(
                repair_state.undo_data, path, self.library.get(entry_id), self.library.prefix_dir(entry_id))
        except (ValueError, KeyError, TypeError) as exc:
            raise SourceError("No compatible repair backup available.") from exc
        self._check_stop()
        before.pop("script_backup", None)  # Settings history and script history have separate undo buttons.
        self._config_undo[entry_id] = (before["at"], journal)
        message = await self.undo_fix_my_game(entry_id, before)
        return message + (" Preserved later edits to " + ", ".join(skipped) if skipped else "")

    async def undo_fix_my_game(self, entry_id: int, before: dict) -> str:
        if self.library.is_running(entry_id):
            raise SourceError("Close the game before undoing repairs.")
        stamp, journal = getattr(self, "_config_undo", {}).get(entry_id, (None, {}))
        if stamp and before.get("at") and stamp > before["at"]:
            raise SourceError("A newer investigation has started. Check the latest repair first.")
        skipped = []
        self._check_stop()
        if before.get("script_backup"):
            backups = script_repair.backups(self.paths.data, entry_id)
            if backups and backups[0].name == before["script_backup"]:
                await self.undo_script_repair(entry_id)
            elif any(path.name == before["script_backup"] for path in backups):
                raise SourceError("Undo more recent script changes first.")
        if stamp and stamp == before.get("at"):
            skipped = await asyncio.to_thread(repairs.restore, journal)
            self._config_undo.pop(entry_id, None)
        pending = self.core.play._followups()
        pending.pop(str(entry_id), None)
        self.core.play._write_followups(pending)
        current = repairs.launch_settings(self.library.get(entry_id))
        previous = before.get("after") or current
        changes = {}
        for key in current:
            if key not in before or current[key] == before[key]:
                continue
            if current[key] != previous.get(key):
                skipped.append(key.replace("_", " "))
            else:
                changes[key] = before[key]
        executable = changes.pop("executable", None)
        if changes:
            self.library.update(entry_id, **changes)
        if executable:
            self.library.set_executable(entry_id, executable)
        if before.get("at"):                       # what this run remembered as solved was not: taken back
            from ezgd.library import tracer
            if tracer.forget(self.core._memory_path(), self.library.get(entry_id).title, float(before["at"])):
                log.info("crash memory: Fix my game's result for entry %s taken back", entry_id)
        self._state_file(entry_id, "watch").unlink(missing_ok=True)
        path = self._state_file(entry_id, "undo")
        if repair_state.read(path).get("before", {}).get("at") == before.get("at"):
            path.unlink(missing_ok=True)
        msg = ("Previous launch settings restored. File repairs, components and registry changes are kept. "
               "Config backups remain beside the originals.")
        return msg + (" Preserved newer changes to " + ", ".join(skipped) if skipped else "")

    FIX_LABELS = {"allow_settings_write": "allowing the game to save settings",
                  "asset_case": "recovering a game asset", "repair_prefix": "recovering the game's prefix", "repair_files": "repairing the game's files", "apply_archive": "applying the fix archive",
                  "winetricks": "installing a component", "enable_fix": "switching on a fix",
                  "set_executable": "choosing another executable", "add_args": "adding launch options",
                  "launch_args": "fixing the launch options", "proton": "switching Proton",
                  "restore_setup": "going back to the setup that worked", "reset_prefix": "rebuilding the prefix"}

    def _recover_script_tests(self):
        for path in (self.paths.data / "diagnosis" / "scripts").glob("*/*.json"):
            if not path.parent.name.isdecimal() or not repair_state.read(path).get("pending"):
                continue
            try:
                entry_id = int(path.parent.name)
                if not self.library.is_running(entry_id):
                    script_repair.restore(path, self.library.get(entry_id))
            except (LibraryError, ValueError, OSError, KeyError, TypeError):
                log.exception("Could not roll back interrupted script repair. Preserved backup.")

    async def apply_script_patch(self, entry_id, token):
        self._require_super_deep()
        self._check_stop()
        last_id, evidence = getattr(self, "_script_evidence", (None, None))
        if last_id != entry_id:
            evidence = None
        entry = self.library.get(entry_id)
        async with self._testing(entry_id):
            try:
                patch = await asyncio.to_thread(script_repair.review, entry,
                                                self.paths.logs / f"game-{entry_id}.log",
                                                self.library.prefix_dir(entry_id), evidence, token)
                self._check_stop()
                if self.library.is_running(entry_id) or self.library.get(entry_id).executable != entry.executable:
                    raise SourceError("Close the game and check the current installation before editing.")
                tx = script_repair.Transaction(self.paths.data, entry)
                try:
                    tx.add(patch)
                    tx.keep()
                except (OSError, ValueError):
                    tx.rollback()
                    raise
            except (OSError, ValueError) as exc:
                raise SourceError(str(exc)) from exc
        self._script_evidence = (None, None)
        self.emit("library_changed", entry_id)
        return "Script edited and backed up. Launch to verify. Undo is available in Diagnose."

    async def undo_script_repair(self, entry_id):
        self._check_stop()
        if self.library.is_running(entry_id):
            raise SourceError("Close the game before restoring its scripts.")
        backups = script_repair.backups(self.paths.data, entry_id)
        if not backups:
            raise SourceError("No script backup available.")
        try:
            attempt = repair_state.read(backups[0]).get("attempt")
            script_repair.restore(backups[0], self.library.get(entry_id))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise SourceError(f"Cannot restore scripts. {exc}") from exc
        if attempt:
            self._update_attempt(attempt, "rolled_back", True)
            pending = self.core.play._followups()
            if pending.get(str(entry_id), {}).get("attempt") == attempt:
                pending.pop(str(entry_id))
                self.core.play._write_followups(pending)
            watch = self._state_file(entry_id, "watch")
            if repair_state.read(watch).get("attempt") == attempt:
                watch.unlink(missing_ok=True)
        self.emit("library_changed", entry_id)
        return "Original game scripts restored."

    async def apply_fix(self, entry_id: int, kind: str, value: str) -> str:
        """Apply a fix from the debugging assistant; the next run of the game then tells whether it helped."""
        self._check_stop()
        await self.core._need_all_parts(entry_id, "Repairs work")
        if kind == "script_patch":
            return await self.apply_script_patch(entry_id, value)
        if kind in ("winetricks", "separate_prefix", "reset_prefix", "repair_prefix", "copy_files", "copy_folder"):
            if self.library.is_running(entry_id):
                raise SourceError("Close the game before applying this repair.")
            # these change the prefix (where the saves are): zip the saves first
            await asyncio.to_thread(self._protect_saves, entry_id)
        originals = {}
        if kind == "asset_case":
            from ezgd.library import game_files
            entry = self.library.get(entry_id)
            pair = game_files.case_pair(Path(entry.executable).parent, value)
            if not pair or not entry.install_path or self.library.is_running(entry_id):
                raise SourceError("Cannot safely restore this game asset.")
            self.library._inside_game(entry, *pair)
            edits = [{"path": str(pair[1])}]
            originals = {pair[1]: None}
        if kind in ("edit", "write_file"):
            edits = json.loads(value) if kind == "edit" else [json.loads(value)]
            self.library._inside_game(self.library.get(entry_id), *(item["path"] for item in edits))
            originals = await asyncio.to_thread(repairs.snapshot, edits)
        self._check_stop()
        settings_only = kind in {"enable_fix", "set_executable", "launch_args", "restore_setup", "set_overrides",
                                 "add_args", "proton"}

        old = repairs.launch_settings(self.library.get(entry_id)) if settings_only else None
        msg = await self._apply_fix(entry_id, kind, value)
        if settings_only and old == repairs.launch_settings(self.library.get(entry_id)):
            return "Already set. No change made."
        if msg.startswith(("Already set.", "No damaged files", "Restored 0 file", "The prefix already fits")):
            return msg
        if originals:
            if not repairs.track(self._journal(entry_id), originals) and len(originals) == len(edits):
                return "Already set. No change made."
        if kind not in ("restore_saves", "system", "open_url", "measure"):
            what = self.FIX_LABELS.get(kind, "the fix")
            if kind == "winetricks":
                what = f"installing {value}"
            self.core.play._expect_followup(entry_id, what, [f"{kind}:{value}"])
        if self._attempt:
            await self._checkpoint_changes(entry_id)
        return msg

    # ------------------------------------------------------------- before the first start
    async def _apply_fix(self, entry_id: int, kind: str, value: str) -> str:
        """Apply a fix from the debugging assistant (file repairs and downloads here, the rest in the library)."""
        import json as _json
        from ezgd.installation import integrity
        e = self.library.get(entry_id)
        log.info("applying fix %s for %s", kind, e.title)
        if kind == "measure":                     # "runs badly": the next play session's frame times are logged
            if not await asyncio.to_thread(self.library.measure_next_session, entry_id):
                raise SourceError("Measuring needs MangoHud — install it in Settings → System check.")
            return "Your next session is measured (frame times, no overlay) — play a while, then open Diagnose."
        if kind == "repair_files":
            rep = await self.integrity_report(entry_id)
            if rep and getattr(self, "_mode", "") == "super_deep" and self._attempt:
                from ezgd.library import advanced
                # Mutable settings and game data have their own copy-first verification.
                root = Path(e.install_path)
                allowed = []
                for issue in rep.issues:
                    file = Path(issue.dest) / issue.rel
                    if file.suffix.lower() not in {".exe", ".dll", ".pck", ".win", ".vpk", ".uasset", ".bank"}:
                        continue
                    try:
                        advanced.redirect(file, root, root)
                    except ValueError:
                        continue
                    if not any(part.lower() in {"userdata", "mods", "plugins", "saves", "saved"}
                               for part in file.relative_to(root).parts):
                        allowed.append(issue)
                rep.issues = allowed
            if rep is None or not rep.issues:
                return "No damaged files were found any more."
            pw = await self.core.entry_password(entry_id)
            r = await asyncio.to_thread(integrity.repair, rep, pw, self.settings.settings.unrar_tool or None)
            if r["failed"]:
                raise SourceError("Some files could not be restored: " + "; ".join(r["failed"]))
            return f"Restored {r['repaired']} file(s) from the archive." + (
                f" {r['no_archive']} could not be restored (their archive is gone) — download the game again."
                if r["no_archive"] else "")
        if kind == "apply_archive":
            spec = _json.loads(value)
            archive, dest = Path(spec["archive"]), Path(spec["dest"])
            pw = await self.core.entry_password(entry_id)
            bdir = await asyncio.to_thread(integrity.backup_overwritten, archive, dest)
            from ezgd.installation import archives as ar
            res = await asyncio.to_thread(ar.extract, archive, dest, password=pw,
                                          rar_tool=self.settings.settings.unrar_tool or None)
            ext_id = self.core.extraction_repo.create(None, entry_id, str(archive), str(dest))
            self.core.extraction_repo.update(ext_id, status="completed", progress=1.0, files_count=res.files)
            self.library._auto_onlinefix_overrides(self.library.get(entry_id))   # a fix's proxy DLLs need it
            self.emit("library_changed", entry_id)
            gone = ""
            if (self.settings.settings.delete_archive_after_extract
                    and not (getattr(self, "_mode", "") == "super_deep" and self._attempt)):
                root = self.core.post.app_folder_of(archive)
                if root is not None and await asyncio.to_thread(self.core.post._delete_archive, archive, root):
                    gone = " The archive was deleted (Settings: delete the archive after extracting)."
            return f"Applied {archive.name} ({res.files} files)" + (
                f"; the files it replaced are kept in {bdir.name}" if bdir else "") + "." + gone
        if kind == "download_fix":
            if not e.game_id:
                raise SourceError("This game is not linked to its page, so the fix cannot be downloaded.")
            recs = self.core._extraction_records(entry_id)
            dest = recs[0]["dest"] if recs else (e.install_path or "")
            prep = await self.core.prepare_download(e.game_id, int(value))
            snap = await self.core.start_prepared(prep["token"], download_folder(self.settings.settings, e.title),
                                             auto_extract=True, extract_dest=dest)
            self.emit("download_added", snap)
            return "The Fix Repair is downloading; it is extracted over the game when it finishes (backups are kept)."
        return await asyncio.to_thread(self.library.apply_diagnosis_fix, entry_id, kind, value)
