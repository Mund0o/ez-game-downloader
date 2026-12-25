"""Bounded, local Super Deep investigation. Only called behind the release gate."""
from __future__ import annotations

import asyncio
import re
import shutil
import time
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from ezgd.library import advanced, crowd, engine_repairs, proton_checks, repair_state, repairs, script_repair, trial_lab as lab
from ezgd.library import deep_history, diagnose, environment_repair as recovery, game_profiles, probes, repair_planner
from ezgd.library import script_lab, source_trace, anticheat, repair_research, investigation
from ezgd.platform.ez_profiles import OPTIONS as EZ_OPTIONS
from ezgd.platform.proton import COMPAT_OPTIONS
from ezgd.sources.base import SourceError


_ENV = {
    "VKD3D_SHADER_CACHE_PATH": "0", "DRI_PRIME": "1", "__NV_PRIME_RENDER_OFFLOAD": "1",
    "__GLX_VENDOR_LIBRARY_NAME": "nvidia", "__VK_LAYER_NV_optimus": "NVIDIA_only",
    "PULSE_LATENCY_MSEC": "90", "WINE_CPU_TOPOLOGY": "8:0,1,2,3,4,5,6,7",
}


# Only flags understood by our own compatibility options. Do not pass arbitrary
# PROTON_* settings through a shell (some tell the runner to start another program).
_SWITCHES = {o.env for o in COMPAT_OPTIONS if o.value in {"0", "1"}} | {
    "DOORSTOP_ENABLED", "DXVK_ENABLE_NVAPI", "DXVK_SHADER_CACHE", "DXVK_HDR", "RENPY_DISABLE_FULLSCREEN",
    "PROTON_HEAP_ZERO_MEMORY", "PROTON_FORCE_LARGE_ADDRESS_AWARE", "PROTON_NO_D7VK",
}


def safe_args(args):
    """Match the generator's literal assignments, including quoted GPU names. No wrappers."""
    if not isinstance(args, str) or len(args) > 2048 or args.count("%command%") > 1:
        return False
    before, token, after = args.partition("%command%")
    if not token:
        before, after = "", args
    if not re.fullmatch(r"[\w .,:=+%-]*", after) or (token and after and not after.startswith(" ")):
        return False
    if before and not before.endswith(" "):
        return False
    while before.strip():
        match = re.match(r" *(\w+)=('[\w .()+,:=-]+'|[\w.,:+=-]+)(?: +|$)", before)
        if not match:
            return False
        name, value = match.groups()
        before = before[match.end():]
        if name == "EZ_PROTON_FIX":
            if value not in EZ_OPTIONS:
                return False
        elif name in _ENV:
            if value != _ENV[name]:
                return False
        elif name in ("DXVK_FILTER_DEVICE_NAME", "VKD3D_FILTER_DEVICE_NAME"):
            if len(value) > 180:
                return False
        elif name in ("LANG", "LC_ALL", "HOST_LC_ALL"):
            if not re.fullmatch(r"(?:C|[a-z]{2}_[A-Z]{2})\.(?:UTF-8|utf8)", value):
                return False
        elif name in {"DXVK_CONFIG", "VKD3D_CONFIG", "VKD3D_FEATURE_LEVEL", "RENPY_RENDERER"}:
            if value not in {"DXVK_CONFIG": {"dxvk.numCompilerThreads=2"},
                              "VKD3D_CONFIG": {"nodxr", "no_upload_hvv"},
                              "VKD3D_FEATURE_LEVEL": {"12_0"}, "RENPY_RENDERER": {"gl2"}}[name]:
                return False
        elif name not in _SWITCHES or value not in {"0", "1"}:
            return False
    return True


@dataclass(frozen=True)
class Limits:
    launches: int = 24
    edits: int = 6
    confirmations: int = 2
    minutes: int = 45

    def __post_init__(self):
        if not (3 <= self.launches <= 40 and 1 <= self.edits <= 10
                and 2 <= self.confirmations <= 5 and 1 <= self.minutes <= 180):
            raise ValueError("Invalid Super Deep test limits.")


class Session:
    def __init__(self, core, entry, step, limits=None):
        core.fixing._require_super_deep()
        self.steam = entry.launch_method == "steam"
        if not safe_args(entry.launch_args or ""):
            raise SourceError("Remove shell wrappers or external paths before testing with Super Deep.")
        self.core, self.library, self.entry = core, core.library, entry
        self.eid, self.step = entry.id, step
        automatic_budget = limits is None
        options = {}
        if limits is None:
            options = repair_state.read(core.paths.data / "diagnosis" / "super-deep.json")
            try:
                limits = Limits(**{k: options[k] for k in ("launches", "edits", "confirmations", "minutes")
                                   if type(options.get(k)) is int})
            except ValueError as exc:
                raise SourceError(str(exc)) from exc
        self.limits = limits
        self.default_tool = core.settings.settings.proton_version
        self.alternative = None
        self.original_runner = None
        self.recovering = False
        self.focus = ("unknown", "", "")
        self.focus_ev = None
        self.loader_cache = {}
        self.steam_inventory = None
        self.reviews = set()
        self.rank_seconds = 60.0
        self.researched = set()
        self.failed_installs = set()
        self.notebook = None
        self.failed_keys = []
        self.leads = []
        self.scratch = core.paths.data / "diagnosis" / "lab"
        self.build = repair_state.build(entry)
        self.patches, self.events = [], []
        self.disabled = []
        self.pins = repair_state.read(core.paths.data / "diagnosis" / "trusted-protons.json")
        self.used = 0
        self.evidence = ""
        self.confirmations = self.limits.confirmations
        self.reliability = {}
        self.tools = set()
        self.api_trials = []
        self.blockers = set()
        self.runners = {}
        self.late = None
        self.symptom = ""
        self.steam_pad = False
        self.first_trace = self.last_source = None
        self.used_detail = self.need_detail = False
        self.deferred = []
        self.tried = set()
        self.deep_failures = {}
        self.skipped_deep = set()
        self.retry_advice = {}
        self.reviewed_layers = ()
        self.review_seconds = 45.0
        self.layers = []
        self.rejected = {}
        self.milestones = set()
        self.pending_patches = []
        self.pending_files = False
        self.pending_dirs = []
        self.pending_seed = None
        self.first_launch = False
        self.deadline = time.monotonic() + self.limits.minutes * 60
        self.budget = self.limits.launches
        self.adaptive = automatic_budget and "launches" not in options
        self.profile_dirs = []
        self.seed = None
        self.staged = {}
        self.restoring = False

    def guard(self):
        self.core.fixing._require_super_deep()
        self.core.fixing._check_stop()
        current = self.library.get(self.eid)
        if (self.library.is_running(self.eid) or current.install_path != self.entry.install_path
                or current.launch_method != self.entry.launch_method
                or self.core.settings.settings.proton_version != self.default_tool
                or repair_state.build(current) != self.build
                or repairs.launch_settings(current) != repairs.launch_settings(self.entry)):
            raise SourceError("The game started or changed during testing. Run Diagnose again.")

    def check_tool(self, overrides, cancel):
        if self.entry.launch_method not in ("auto", "proton", "steam") or not self.entry.executable.lower().endswith(".exe"):
            return
        name = overrides.get("proton_version") or self.entry.proton_version or self.default_tool
        tool = self.library._proton_named(self.entry, name)
        if name and (not tool or tool.name != name):
            raise ValueError("Selected Proton build is unavailable.")
        if tool and not proton_checks.allowed(self.library, tool, self.pins, cancel):
            raise ValueError("Super Deep needs an installed Steam Proton build or a pinned custom build.")
        return tool

    def alternatives(self):
        """None means the selected setup can be tested. An empty list means offline evidence only."""
        if self.entry.launch_method not in ("auto", "proton", "steam") or not self.entry.executable.lower().endswith(".exe"):
            return None
        cancel = self.core.fixing._trial_cancel
        selected = self.entry.proton_version or self.default_tool
        current = self.library._proton_named(self.entry, selected)
        if not selected and not current:
            return None  # automatic Wine / native fallback
        if (current and (not selected or selected == current.name)
                and proton_checks.allowed(self.library, current, self.pins, cancel)):
            return None
        candidates = []
        for tool in self.library.protons(refresh=True):
            lab.check_cancel(cancel)
            if proton_checks.allowed(self.library, tool, self.pins, cancel):
                candidates.append(tool)
        return candidates

    async def recover_runner(self, tools, diagnosis, verdict):
        """The original runner cannot be used. Keep its identity separate from every verified test."""
        report = self.report
        prefix = self.library.prefix_dir(self.eid)
        selected = self.entry.proton_version or self.default_tool or getattr(
            self.library._proton_for(self.entry), "name", "selected Proton")
        note = f"Could not verify {selected}. Checking the original logs and verified alternatives."
        report["notes"].append(note)
        self.step("Investigating", "running", note)
        last = await asyncio.to_thread(diagnose.last_run, self.core.paths.logs / f"game-{self.eid}.log")
        original = last.text[-200000:] + "\n" + "\n".join(
            str(line)[:500] for row in diagnosis["findings"][:10] for line in row.get("evidence", [])[:3])
        loads = await asyncio.to_thread(proton_checks.load_report, self.entry, prefix, tools, original,
                                        self.core.fixing._trial_cancel)
        report["load_failures"] = loads
        reason = proton_checks.load_reason(loads)
        if reason:
            self.step("Investigating", "done", reason)
            report["notes"].append(reason)
        report.update(await asyncio.to_thread(proton_checks.scan, self.entry, prefix, None, original))
        if not tools:
            cause = reason or diagnosis["summary"]
            return dict(verdict, reason=f"{cause} No verified test runner is available. Install Proton Experimental "
                        "in Steam or install GE-Proton through Settings, then retry Super Deep.")
        tools.sort(key=lambda tool: -sum(tool.name in row["runners"] for row in loads))
        self.tools.update(t.name for t in tools)
        self.runners = {t.name: t for t in tools}
        self.original_runner = None
        self.recovering = True
        base = winner = None
        best = -1
        for tool in tools:
            if self.budget - self.used < self.confirmations:
                break
            ov = {"proton_version": tool.name}
            label = "Try verified " + tool.name
            self.tried.add(repair_state.digest(ov))
            trial = await self.test(label, ov)
            # Keep evidence from a failed confirmation as a new lead for the settings search.
            for repeat in range(2, self.confirmations + 1):
                if not lab.menu(trial):
                    break
                trial = await self.test(f"{label} · confirm {repeat}", ov)
            if trial.get("outcome") == "error":
                report["notes"].append(f"{tool.name} · {trial.get('detail', 'test unavailable')}")
                continue
            if lab.menu(trial):
                winner = dict(label=tool.name, overrides=ov)
                break
            if trial["outcome"] in ("crashed", "exited", "symptom") or trial.get("stuck"):
                signal = investigation.signature(self.last_ev, trial)
                score = 2 * int("drawing frames" in (trial.get("progress") or ())) + int(signal[0] != "unknown")
                if score > best:
                    best = score
                    base = (tool, trial, self.last_ev, self.evidence, self.plans, self.repeated, self.last_source)
        self.recovering = False
        if not base and not winner:
            return dict(verdict, reason=(reason or diagnosis["summary"]) +
                        " No verified alternative completed repeated menu checks.")
        if not winner:
            # Resume the common pipeline with a coherent snapshot of the best verified baseline.
            (self.alternative, trial, self.last_ev, self.evidence, self.plans,
             self.repeated, self.last_source) = base
            self.original_runner = self.alternative.name
            return trial
        ov = self.with_runner(winner["overrides"])
        await self.verify_source()
        if not self.supported(ov):
            return dict(verdict, reason="The verified setup changed. Run Super Deep again.")
        await asyncio.to_thread(self.check_tool, ov, self.core.fixing._trial_cancel)
        self.core.fixing._trial_setup = repair_state.digest(ov)
        message = await self.core.fixing.apply_trial(self.eid, ov)
        verdict["applied"].append(message)
        return dict(verdict, status="trying", kept=winner["label"], checked="repeated menu checks",
                    reason=f"Repeated menu checks passed with {ov['proton_version']}. Verify the original issue in play.")

    def with_runner(self, ov):
        if self.alternative and not (ov or {}).get("proton_version"):
            return dict(ov or {}, proton_version=self.alternative.name)
        return ov

    def launch(self, eid, cand, n, cancel, **kw):
        if time.monotonic() >= self.deadline:
            raise SourceError("Super Deep reached its time limit. No further tests were started.")
        if self.used >= self.budget:
            raise SourceError("Reached the Super Deep test limit. No unverified changes kept.")
        if not safe_args(cand["overrides"].get("launch_args", "")):
            raise ValueError("Unsupported launch options in test.")
        self.used += 1
        self.check_tool(cand["overrides"], cancel)
        with lab.installation(self.entry, self.scratch, cancel, disabled=self.disabled,
                              patches=self.patches) as trial:
            if getattr(self, "binary", None) and lab.digest(Path(trial.executable), cancel) != self.binary:
                raise ValueError("The executable changed while copying. Restart diagnosis.")
            if self.restoring:
                recovery.publish_files(Path(trial.install_path), self.differences, self.staged, cancel, trial=True)
            if self.steam:
                # Mirror steamrun.play inside the copy. A steam:// URL would launch the real installation.
                from ezgd.library.models import LaunchMethod
                trial.launch_method = LaunchMethod.AUTO
            trial._first_launch = self.first_launch
            trial._profile_dirs = self.profile_dirs
            if self.seed:
                trial._recovery_prefix = self.seed
            trial._loader_focus = self.focus[1] if self.focus[0] == "loader" else ""
            if self.need_detail and not self.used_detail and cand["overrides"]:
                kw["deep"] = True
                self.used_detail = True
            trial._trial_deadline = self.deadline
            run = self.library.run_trial(eid, cand, n, cancel, trial_entry=trial, **kw)
            lab.check_cancel(cancel)
            ev = self.library.trial_evidence.get(eid, {}).get(n, {})
            self.last_ev = dict(ev)
            if run.get("handoff"):
                self.report["handoff"] = run["handoff"]
            self.last_ev["extra"] = (ev.get("extra") or "") + "\n" + (ev.get("graphics") or "")
            self.evidence = "\n".join((ev.get(k) or "")[-96000:] for k in ("text", "extra", "graphics"))
            if getattr(self, "report", None):
                name = cand["overrides"].get("proton_version") or self.entry.proton_version or self.default_tool
                if not name and trial.executable.lower().endswith(".exe"):
                    name = getattr(self.library._proton_for(self.entry), "name", None)
                self.report.setdefault("comparisons", []).append(dict(
                    runner=name or "default", trial=n, outcome=run.get("outcome"), picture=run.get("picture"),
                    comparable=run.get("comparable", True), faults=ev.get("faults", []),
                    threads=run.get("thread_state"), settings=repair_state.digest(cand["overrides"])))
            from ezgd.library import errorbox
            dialogs = "\n".join(errorbox.messages(self.evidence))
            failures = proton_checks.missing_libraries(dialogs)
            if failures:
                self.report.setdefault("loader_errors", []).append(dict(trial=n, dlls=failures))
                if lab.menu(run):
                    run.update(outcome="symptom", detail=f"The game still cannot load {failures[0]}.")
            stubs = proton_checks.stubs(self.evidence)
            if stubs or self.blockers:
                tool = self.library._proton_for(self.entry)
                name = cand["overrides"].get("proton_version") or (tool.name if tool else "default")
                repeats = self.blockers & stubs
                if repeats and lab.menu(run):
                    run.update(outcome="symptom", detail="The same Windows API failure recurred at startup.")
                if run.get("outcome") in ("crashed", "exited", "symptom"):
                    self.blockers.update(stubs)
                self.api_trials.append(dict(build=name, calls=sorted(stubs)[:20], result=run["outcome"]))
            self.events.append(ev.get("timeline") or lab.timeline(ev))
            self.repeated = script_repair.recurs(trial, self.patches, ev)
            self.plans = script_repair.trial_plans(trial, ev)
            self.last_source = None
            if (self.core.settings.settings.brain_code_repairs and self.core.settings.settings.brain_enabled
                    and (not cand["overrides"] or self.recovering) and not self.patches and not self.plans and not lab.menu(run)):
                self.last_source = source_trace.trace(trial, ev)
            return run

    async def review_retries(self, candidates):
        """Ask for preferences on the available experiments, never turn history into a veto."""
        self.reviewed_layers = tuple(self.layers)
        self.retry_advice = {}
        if not self.deep_failures or not self.core.settings.settings.brain_enabled:
            return
        cases = {}
        for candidate in candidates:
            ov = candidate["overrides"]
            if not self.supported(ov):
                continue
            key = repair_state.digest(ov)
            cases[key] = (candidate["label"], self.deep_failures.get(key),
                          self.profile_scores.get(key, 0), self.report.get("community", {}).get(key))
        if not cases.keys() & self.deep_failures.keys():
            return
        started = time.monotonic()
        remaining = min(self.review_seconds, self.deadline - started - 30)
        if remaining <= 0:
            return
        # Group prior tests with alternatives. A timeout leaves unreviewed choices available.
        keys = list(cases)
        try:
            async with asyncio.timeout(remaining):
                for i in range(0, len(keys), 8):
                    self.core.fixing._check_stop()
                    batch = {k: cases[k] for k in keys[i:i + 8]}
                    if batch.keys() & self.deep_failures.keys():
                        self.retry_advice.update(await self.core.brain.review_retries(self, batch))
        except TimeoutError:
            self.report["notes"].append("The Brain ran out of review time. Other tests remain available.")
        finally:
            self.review_seconds -= time.monotonic() - started
        self.core.fixing._check_stop()
        if not self.core.settings.settings.brain_enabled or not self.core.brain.idle():
            self.retry_advice.clear()
            return
        self.retry_advice = deep_history.check_advice(
            cases, self.retry_advice, changed=bool(self.layers or self.report.get("changes") or self.confirmations >= 4),
            current_errors=deep_history.error_codes(self.base_ev))
        if self.retry_advice:
            self.report.setdefault("retry_reviews", []).append(dict(
                reviewed=len(self.retry_advice), prioritized=list(self.retry_advice.values()).count("R"),
                neutral=list(self.retry_advice.values()).count("X")))
            def priority(candidate):
                key = repair_state.digest(candidate["overrides"])
                if self.profile_scores.get(key) == 100 or key == self.previous:
                    return -2
                return {"R": -1, "S": 1}.get(self.retry_advice.get(key), 0)
            candidates.sort(key=priority)

    def defer_retry(self, ov):
        if (not ov or not self.retry_advice or tuple(self.layers) != self.reviewed_layers
                or not self.core.settings.settings.brain_enabled):
            return False
        key = repair_state.digest(ov)
        if key not in self.deep_failures or self.retry_advice.get(key) != "S":
            return False
        self.skipped_deep.add(key)
        return True

    async def test(self, label, overrides=None):
        self.guard()
        overrides = self.with_runner(overrides)
        if self.defer_retry(overrides):
            return dict(outcome="skipped", comparable=False, detail="The Brain suggested skipping this repeat.")
        if overrides:
            self.skipped_deep.discard(repair_state.digest(overrides))
        self.step("Testing", "running", label)
        n = len(self.core.fixing._trial_log) + 1
        cand = dict(label=label, overrides=overrides or {})
        try:
            result = await self.core.fixing._test_setup(self.eid, cand, n, self.core.fixing._trial_cancel, lab=self)
        except InterruptedError:
            self.core.fixing._check_stop()
            raise
        self.guard()
        if self.patches and (self.plans or self.repeated) and lab.menu(result):
            result.update(outcome="symptom", detail="A script error persisted at the menu.")
        comparisons = getattr(self, "report", {}).get("comparisons", [])
        if comparisons and comparisons[-1].get("trial") == n:
            comparisons[-1].update(outcome=result.get("outcome"), comparable=bool(
                result.get("comparable", True) and not result.get("rejected") and result.get("outcome") != "error"))
        if overrides and (result.get("outcome") == "error" or result.get("rejected")
                          or not result.get("comparable", True)):
            # One unusable alternative must not end the entire investigation.
            return dict(result, outcome="error", comparable=False)
        if (not result.get("comparable", True) or result.get("rejected")
                or not self.library.trial_evidence.get(self.eid, {}).get(n)):
            raise SourceError("The test could not reproduce the original environment.")
        sample = self.reliability.setdefault(repair_state.digest(
            [overrides, self.disabled, sorted(self.staged) if self.restoring else [], self.profile_dirs,
             bool(self.seed), [p.token for p in self.patches]]), {"passes": 0, "tests": 0})
        sample["tests"] += 1
        sample["passes"] += int(lab.menu(result))
        return result

    async def confirm(self, label, ov=None):
        for i in range(self.confirmations - 1):
            if not lab.menu(await self.test(f"{label} · confirm {i + 2}", ov)):
                return False
        return True

    async def script_test(self, expected, first=None):
        owner = self.library.script_trial
        self.library.script_trial = self.eid
        try:
            run = first or await self.test("Reproduce script error")
            while run["outcome"] in ("crashed", "exited", "symptom") and len(self.plans) == 1:
                patch = self.plans[0]
                if (len(self.patches) >= self.limits.edits or self.repeated
                        or (not self.patches and patch.token not in expected)
                        or any(p.location == patch.location or p.token == patch.token for p in self.patches)):
                    break
                self.patches.append(patch)
                run = await self.test("Test " + patch.preview)
                if not lab.menu(run):
                    if (not self.repeated and not self.plans and run["outcome"] in ("crashed", "symptom", "exited")
                            and getattr(self, "base_ev", None)):
                        self.deferred = list(self.patches)
                        self.deferred_ev = self.last_ev
                    continue
                for i in range(self.confirmations - 1):
                    if self.repeated or self.plans:
                        return
                    run = await self.test(f"Script verification {i + 2}")
                    if not lab.menu(run):
                        return
                if self.repeated or self.plans:
                    return
                return await self.commit_patches()
        finally:
            self.patches.clear()
            self.library.script_trial = owner

    async def verify_source(self):
        if hasattr(self, "binary"):
            current = await asyncio.to_thread(lab.digest, Path(self.entry.executable), self.core.fixing._trial_cancel)
            if current != self.binary:
                raise ValueError("The executable changed during verification.")
        self.guard()
        if self.alternative:
            await asyncio.to_thread(self.check_tool, self.with_runner({}), self.core.fixing._trial_cancel)
            self.guard()

    async def commit_patches(self):
        await self.verify_source()
        if any(p.rule in ("generated-guard", "linux-asset") for p in self.patches):
            raise ValueError("Generated edits require tracked publication.")
        tx = script_repair.Transaction(self.core.paths.data, self.entry, self.core.fixing._attempt)
        try:
            for change in self.patches:
                tx.add(change)
            tx.keep()
        except (OSError, ValueError):
            tx.rollback()
            raise
        return tx.path.name

    async def config_test(self, patch):
        self.patches.append(patch)
        try:
            for _ in range(self.confirmations):
                run = await self.test("Check reconstructed " + patch.name)
                if not lab.menu(run) or self.plans or re.search(
                        r"(?im)^(?=.*\b" + re.escape(patch.name) + r"\b)(?=.*(?:invalid|missing|failed|error))",
                        self.evidence):
                    return
            return await self.commit_patches()
        finally:
            self.patches.clear()

    async def isolate(self, mods):
        async def passes(group):
            if self.budget - self.used < self.confirmations:
                return False
            self.disabled = group
            return lab.menu(await self.test(f"Test without {len(group)} add-on(s)"))
        try:
            if mods and self.budget - self.used >= self.confirmations and await passes(mods):
                self.disabled = await lab.minimize(mods, passes,
                                                   exhausted=lambda: self.budget - self.used < self.confirmations)
                if await self.confirm("Confirm add-on conflict"):
                    return self.disabled
        finally:
            self.disabled = []

    @staticmethod
    def accept(run):
        return lab.menu(run)

    def supported(self, ov):
        if not ov or set(ov) - {"launch_args", "compat", "proton_version", "winetricks",
                                "executable", "edits", "registry"}:
            return False
        if (self.patches or self.seed) and "executable" in ov:
            return False
        if self.seed and "proton_version" in ov and ov["proton_version"] != getattr(self.alternative, "name", None):
            return False
        if ov.get("proton_version") and ov["proton_version"] not in self.tools:
            return False
        if "proton_version" in ov and not ov["proton_version"] and self.entry.proton_version:
            return False
        if "winetricks" in ov and (not advanced.runtime_verbs(ov["winetricks"]) or not shutil.which("winetricks")):
            return False
        if self.steam_pad and set((ov.get("compat") or {}).get("options", [])) & {"prefer_sdl", "no_steaminput"}:
            return False
        if "launch_args" in ov and not safe_args(ov["launch_args"]):
            return False
        if "EZ_PROTON_FIX=" in ov.get("launch_args", ""):
            from ezgd.platform import ez_proton
            if ov.get("proton_version", getattr(self, "original_runner", None)) != ez_proton.NAME:
                return False
        root, prefix = Path(self.entry.install_path), self.library.prefix_dir(self.eid)
        try:
            if "executable" in ov:
                exe = advanced.redirect(Path(ov["executable"]), root, root)
                if not exe.is_file() or exe.suffix.lower() != ".exe":
                    return False
            if "edits" in ov:
                advanced.remap(ov["edits"], self.entry, self.entry, prefix, prefix)
            for reg in ov.get("registry", []):
                file = advanced.redirect(Path(reg), root, root)
                if file.suffix.lower() != ".reg" or not file.is_file():
                    return False
        except (ValueError, OSError, KeyError, TypeError):
            return False
        return repairs.changes_setup(self.entry, ov)

    async def follow(self, ev):
        """Run diagnosis against the newest trial, without applying any suggestion to the installation."""
        self.guard()
        current = await asyncio.to_thread(self.library.diagnose, self.eid, None, False, self.symptom,
                                          None, None, None, ev)
        options, chain, trace = advanced.evidence_choices(self.core, self.entry, ev, current)
        if self.first_trace is None:
            self.first_trace = trace
            self.need_detail = not options and not getattr(trace, "keys_traced", False)
        self.report.setdefault("investigations", []).append(chain[:6])
        if self.entry.executable.lower().endswith(".exe") and proton_checks.stubs(self.evidence):
            options[:0] = proton_checks.fallbacks(self.entry, self.evidence)
            if self.runners:
                self.report["unimplemented"] = sorted(self.blockers)[:20]
                matrix = await asyncio.to_thread(proton_checks.compare_builds, self.entry, self.report,
                                                  self.runners.values(), self.core.fixing._trial_cancel)
                self.report["providers"] = matrix
                alternatives = [dict(label="Compare Windows API support · " + name,
                                     overrides={"proton_version": name}) for name in self.runners
                                if name != ev.get("overrides", {}).get("proton_version")
                                and name != self.original_runner]
                alternatives.sort(key=lambda opt: -proton_checks.api_score(opt, matrix))
                options[:0] = alternatives[:2]
        if renderer := engine_repairs.renderer(self.entry, self.evidence):
            options.insert(0, renderer)
        return options, current

    async def candidates(self, diagnosis, current):
        generated = diagnosis.get("generated", []) + diagnosis.get("generated_deep", [])
        # Use the same generation and filtering as Deep. Apply this session's
        # test budget after scoring the complete set against the exact failure.
        choices = self.library.trial_candidates(self.eid, diagnosis["findings"], generated, deep=True,
                                                all_candidates=True)
        tools = self.tools
        trusted = []
        if current:
            trusted.append(current)
            tools.add(current.name)
        if self.entry.launch_method in ("auto", "proton", "steam") and self.entry.executable.lower().endswith(".exe"):
            for tool in self.library.protons():
                if tool != current and await asyncio.to_thread(proton_checks.allowed, self.library, tool,
                                                              self.pins, self.core.fixing._trial_cancel):
                    trusted.append(tool)
                    tools.add(tool.name)
                    choices.append(dict(label=f"Test {tool.name}", overrides={"proton_version": tool.name}))

        self.original_runner = current.name if current else None
        self.runners = {tool.name: tool for tool in trusted}
        if self.report.get("api_gaps") or self.report.get("unimplemented"):
            self.report["providers"] = await asyncio.to_thread(proton_checks.compare_builds, self.entry,
                                                               self.report, trusted, self.core.fixing._trial_cancel)
        runtime = proton_checks.runtimes(self.report) if self.report.get("runtime") else None
        if runtime and shutil.which("winetricks"):
            choices.insert(0, runtime)
        if self.entry.executable.lower().endswith(".exe"):
            choices = proton_checks.fallbacks(self.entry, self.original_error) + choices
        choices = engine_repairs.specific(self.entry, self.original_error, self.symptom, choices, current) + choices
        from ezgd.library import ez_trials
        choices = ez_trials.choices(self.entry, self.original_error, self.runners, self.original_runner) + choices
        result = {}
        for choice in choices:
            ov = choice["overrides"]
            if (choice.get("gen_id") == "locale:en" and self.entry.executable.lower().endswith(".exe")
                    and self.entry.launch_method in ("auto", "proton", "steam")):
                ov = dict(ov, launch_args=ov["launch_args"].replace("LC_ALL=en_US.", "HOST_LC_ALL=en_US.", 1))
                choice = dict(choice, overrides=ov)
            if self.supported(ov):
                result.setdefault(repair_state.digest(ov), choice)
            elif ov and repairs.changes_setup(self.entry, ov):
                label = choice["label"]
                if "WINEDLLOVERRIDES=" in ov.get("launch_args", ""):
                    label += " (unverified library override)"
                elif ov.get("proton_version") and ov["proton_version"] not in self.tools:
                    label += " (runner unavailable or unverified)"
                self.rejected[repair_state.digest(ov)] = label
        return result

    async def reduce_setup(self, ov):
        """Try removing individual settings, preserving everything the player already had."""
        original = self.entry.compat_config.to_dict()
        parts = []
        for key, value in ov.items():
            # A fallback runner is mandatory in every test, including reduction.
            if key == "proton_version" and self.alternative and value == self.alternative.name:
                continue
            if key == "compat":
                for k, v in value.items():
                    if k in ("fixes", "options") and set(original[k]) <= set(v):
                        parts.extend((k, item) for item in v if item not in original[k])
                    elif v != original.get(k):
                        parts.append(("compat", (k, v)))
            elif key in ("winetricks", "edits", "registry"):
                parts.extend((key, item) for item in value)
            else:
                parts.append((key, value))

        def assemble(group):
            result = {}
            for key, value in group:
                if key in ("winetricks", "edits", "registry"):
                    result.setdefault(key, []).append(value)
                elif key in ("fixes", "options", "compat"):
                    cfg = result.setdefault("compat", dict(original))
                    if key == "compat":
                        cfg[value[0]] = value[1]
                    else:
                        cfg[key] = [*cfg[key], value]
                else:
                    result[key] = value
            return result

        async def passes(group):
            if self.budget - self.used < self.confirmations:
                return False
            return lab.menu(await self.test("Check which settings are needed", assemble(group)))

        if 1 < len(parts) <= 16:
            reduced = await lab.minimize(parts, passes)
            if len(reduced) < len(parts):
                return assemble(reduced)
        return ov

    async def narrow_regression(self, versions, choices):
        """Bisect gaps between confirmed passes and crashes using available official builds."""
        tested = {name for name, _ in versions}
        available = {c["overrides"]["proton_version"] for c in choices.values()
                     if set(c["overrides"]) == {"proton_version"}}
        while self.used + self.confirmations <= self.budget:
            boundaries = lab.regression(versions)
            if not boundaries:
                break
            lower, upper = map(lab.version, boundaries[0])
            between = sorted((name for name in available - tested if lab.version(name)
                              and lab.family(name) == lab.family(boundaries[0][0])
                              and lower < lab.version(name) < upper), key=lab.version)
            if not between:
                break
            name = between[len(between) // 2]
            tested.add(name)
            ov = {"proton_version": name}
            run = await self.test("Narrow the regression with " + name, ov)
            if not lab.menu(run) or await self.confirm("Confirm " + name, ov):
                versions.append((name, run))

    def select_layers(self, layers):
        self.restoring = "assets" in layers
        self.profile_dirs = self.pending_dirs if "folders" in layers else []
        self.seed = self.pending_seed[0] if "prefix" in layers else None
        self.patches = ((list(self.deferred) if "scripts" in layers else [])
                        + (self.pending_patches if "preferences" in layers else []))
        self.layers = list(layers)

    async def trim_assets(self, ov):
        """Try restoring fewer files so unrelated customizations survive a successful repair."""
        original = self.staged
        if len(original) <= 1:
            self.report["restored_assets"] = list(original)
            return

        async def passes(names):
            if self.budget - self.used < self.confirmations:
                return False
            self.staged = {name: original[name] for name in names}
            try:
                return (lab.menu(await self.test("Check which assets are needed", ov))
                        and await self.confirm("Verify smaller asset repair", ov))
            finally:
                self.staged = original

        kept = await lab.minimize(list(original), passes,
                                  exhausted=lambda: self.budget - self.used < self.confirmations)
        self.staged = {name: original[name] for name in kept}
        self.report["restored_assets"] = kept

    async def trim_layers(self, ov):
        # Drop a whole category only after repeated positive tests without it.
        for layer in (k for k in ("prefix", "assets", "preferences", "scripts", "folders") if k in self.layers):
            if self.budget - self.used < self.confirmations:
                break
            original = self.layers
            self.select_layers([x for x in original if x != layer])
            if (not lab.menu(await self.test("Check without " + layer, ov))
                    or not await self.confirm("Check without " + layer, ov)):
                self.select_layers(original)

    async def layered_settings(self, diagnosis, base):
        layers = [k for k, v in (("scripts", self.deferred), ("preferences", self.pending_patches),
                                  ("assets", self.pending_files), ("folders", self.pending_dirs),
                                  ("prefix", self.pending_seed)) if v]
        self.select_layers(layers)
        if layers:
            if len(layers) > 1 and self.budget - self.used >= self.confirmations:
                run = await self.test("Combine isolated repairs")
                if lab.menu(run) and await self.confirm("Combined repairs"):
                    return dict(label="Combined repairs", overrides={}), []
                self.initial[:0] = (await self.follow(self.last_ev))[0]
            elif self.deferred:
                self.evidence = self.deferred_ev.get("extra", "") + "\n" + (self.deferred_ev.get("text") or "")
                self.initial[:0] = (await self.follow(self.deferred_ev))[0]
            # Leave room for independent solutions if the staged changes interact badly.
            reserve = min(8, max(0, (self.budget - self.used) // 3))
            self.budget -= reserve
            try:
                found, versions = await self.settings(diagnosis, base)
            finally:
                self.budget = min(40, self.budget + reserve)
            if found:
                return found, versions
            self.select_layers([])
            self.tried.clear()
        return await self.settings(diagnosis, base)

    def set_profile(self, inventory, history):
        current = game_profiles.profile(self.entry, inventory, self.binary, self.environment,
                                        self.symptom, self.base_ev)
        self.report["game_profile"] = current
        self.recipe = current["identity"]
        self.profile_scores = game_profiles.preferences(current, history)
        if self.previous and self.profile_scores.get(self.previous) != 100:
            self.previous = ""

    async def inspect_failure(self, ev, run):
        self.focus_ev = ev
        self.focus = investigation.signature(ev, run)
        kind, name, code = self.focus
        clues = ev.get("crash_clues") or investigation.crash_clues(ev, run.get("handoff", ()))
        self.report["implicated"] = clues["implicated"]
        if clues["stack"] or clues["children"]:
            self.report.setdefault("crash_clues", []).append(clues)
        delta = ev.get("runtime_delta", {})
        if delta.get("missing") or delta.get("extra"):
            self.report.setdefault("environment_differences", []).append(delta)
        rows = []
        if kind == "loader":
            if name not in self.loader_cache:
                self.loader_cache[name] = await asyncio.to_thread(
                    proton_checks.load_report, self.entry, self.library.prefix_dir(self.eid),
                    self.runners.values(), "Failed to load " + name, self.core.fixing._trial_cancel)
            rows = self.loader_cache[name]
            if rows:
                if self.steam_inventory is None:
                    self.steam_inventory = await asyncio.to_thread(self.library.steam_reference, self.entry) or {}
                for row in rows:
                    # A matching Steam installation is a reference only. Never load,
                    # copy or register its binaries in the trial or real prefix.
                    names = self.steam_inventory.get("dlls" + str(row["bits"]), ())
                    row["steam_matches"] = [dll for dll in [row["dll"], *row["dependencies"]] if dll in names]
                self.report["load_failures"] = rows
            if ev.get("lookups"):
                self.report.setdefault("lookup_history", []).append(ev["lookups"])
            topics = ["loader-" + code]
            if any(r.get("game") or r.get("prefix") or r.get("dependencies") for r in rows):
                topics.append("dependency-search")
            for topic in topics:
                if (topic not in repair_research.REFERENCES or topic in self.researched
                        or anticheat.mentioned(self.evidence) or time.monotonic() + 10 >= self.deadline):
                    continue
                self.researched.add(topic)
                ref = await self.core.brain.reference(topic)
                self.core.fixing._check_stop()
                if ref:
                    self.report.setdefault("references", []).append(ref.url + "#" + ref.anchor)
                    self.report["notes"].append(ref.fact)
                    self.report.setdefault("verified_facts", []).append(ref.fact)
        ideas, tests = investigation.experiments(self.focus, rows, delta, ev.get("lookups", ()))
        hypotheses = self.report.setdefault("hypotheses", [])
        for idea in ideas:
            if idea not in hypotheses and len(hypotheses) < 30:
                hypotheses.append(idea)
                self.step("Investigating", "running", idea)
        return [action for action in tests if self.supported(action["overrides"])]

    async def order_tests(self, candidates):
        """Spend the shared ranking allowance once per distinct failure, never per retry."""
        remaining = min(self.rank_seconds, self.deadline - time.monotonic() - 30)
        if (len(candidates) > 1 and self.focus not in self.reviews
                and not self.core.fixing._trial_cancel.is_set() and remaining > 0):
            self.reviews.add(self.focus)
            started = time.monotonic()
            try:
                async with asyncio.timeout(remaining):
                    await self.core.brain.rank(self, candidates)
            except TimeoutError:
                self.report["notes"].append("The Brain timed out. Continuing in the usual test order.")
            finally:
                self.rank_seconds -= time.monotonic() - started
            self.core.fixing._check_stop()
        candidates.sort(key=lambda c: investigation.relevance(c, self.focus, self.report))

    async def final_review(self, candidates, branches, tested, saved_key):
        """Revisit unused options and branch combinations while a confirmation still fits."""
        remaining = []
        for action in candidates:
            ov = self.with_runner(action["overrides"])
            if (saved_key(ov) not in tested and repair_state.digest(ov) not in self.tried
                    and self.supported(ov) and not self.defer_retry(ov)):
                remaining.append(dict(action, overrides=ov))
        for parent, options in branches.values():
            for option in options:
                merged = advanced.combine(parent, option["overrides"], self.entry)
                if merged and self.supported(merged) and saved_key(merged) not in tested:
                    remaining.insert(0, dict(label="Revisit changed failure · " + option["label"],
                                             overrides=merged, combined=True))
        queue = [action for action in {saved_key(c["overrides"]): c for c in remaining}.values()
                 if not self.defer_retry(action["overrides"])]
        self.report.setdefault("reviews", []).append(dict(
            pending=len(queue), branches=len(branches), failures=len(tested)))
        self.step("Investigating", "running", "Reviewing unresolved evidence and untested repairs")
        self.reviews.discard(self.focus)
        await self.order_tests(queue)
        return queue

    async def settings(self, diagnosis, baseline):
        current = self.alternative or self.library._proton_for(self.entry)
        versions = [(current.name, baseline)] if current else []
        choices = await self.candidates(diagnosis, current)
        for action in reversed(self.initial):
            if self.supported(action["overrides"]):
                key = repair_state.digest(action["overrides"])
                choices = {key: action, **choices}
        candidates = list(choices.values())
        if self.alternative:
            # Rank, record and verify the actual setup, including the replacement runner.
            candidates = [dict(c, overrides=self.with_runner(c["overrides"])) for c in candidates]
        if self.report["unimplemented"] or self.report["api_gaps"]:
            matrix = self.report.get("providers", {})
            candidates.sort(key=lambda c: (-proton_checks.api_score(c, matrix),
                                           "proton_version" not in c["overrides"]))
        if rates := await asyncio.to_thread(self.core.sharing.rates):
            scores = {}
            for key, choice in choices.items():
                if sample := rates.get(self.scope(key)):
                    passed, total = sample
                    self.report.setdefault("community", {})[key] = {"passed": passed, "total": total}
                    scores[key] = (passed + 2) / (total + 4)
            candidates.sort(key=lambda c: -scores.get(repair_state.digest(c["overrides"]), 0.5))
        votes = advanced.recipes(self.core.paths.data, self.recipe)
        votes.update(self.profile_scores)
        if votes and not self.layers:
            restored = await asyncio.to_thread(advanced.recipe_combinations, self.entry, candidates, votes)
            for key, option in restored.items():
                if self.supported(option["overrides"]):
                    choices[key] = option
                    candidates.append(option)
        candidates.sort(key=lambda c: -votes.get(repair_state.digest(c["overrides"]), 0))
        additions = await self.inspect_failure(self.base_ev, baseline)
        for action in additions:
            action["overrides"] = self.with_runner(action["overrides"])
        candidates = list({repair_state.digest(c["overrides"]): c for c in candidates + additions}.values())
        await self.order_tests(candidates)
        # Verified matches and negative feedback take precedence over a speculative ranking.
        if not self.layers:
            candidates.sort(key=lambda c: -votes.get(repair_state.digest(c["overrides"]), 0))
            if candidates and votes.get(repair_state.digest(candidates[0]["overrides"]), 0) > 0:
                self.report["notes"].append("Retesting a repair confirmed for a matching failure.")
        prior_failures = getattr(self.core.fixing, "_past_failures", set()) - self.deep_failures.keys()
        candidates.sort(key=lambda c: repair_state.digest(c["overrides"]) in prior_failures)
        if self.previous not in prior_failures and choices.get(self.previous) in candidates:
            candidates.insert(0, candidates.pop(candidates.index(choices[self.previous])))
        await self.review_retries(candidates)
        # Memory can influence priority only. Every candidate must be regenerated locally.
        def saved_key(ov):
            return repair_state.digest([self.layers, investigation.effective_key(self.entry, self.with_runner(ov))])

        def priority(candidate):
            key = saved_key(candidate["overrides"])
            if key in self.notebook.promising:
                return -1
            confirmed = votes.get(repair_state.digest(candidate["overrides"]), 0) > 0
            return int(key in self.notebook.failed and not confirmed)

        candidates.sort(key=priority)
        # Only use options validated for this run, even when combining prior failures.
        failed, ready = [], []
        for candidate in candidates:
            ov = candidate["overrides"]
            if self.defer_retry(ov):
                prior = self.deep_failures[repair_state.digest(ov)]
                if prior["outcome"] in deep_history.FAILURES:
                    failed.append(dict(candidate, outcome=prior["outcome"], progress=prior.get("progress", [])))
            else:
                ready.append(candidate)
        candidates = ready
        winner = None
        queue = candidates[:10]
        tested = set()
        branches = {}
        reviewed = combinations = False
        while self.budget - self.used >= self.confirmations:
            if not queue and not combinations:
                combinations = True
                queue = (self.library.combine_candidates(failed)[:3] + repair_planner.triples(failed)
                         + candidates[10:])
                await self.order_tests(queue)
                queue.sort(key=priority)
            # Reserve a final review even when there are still generic tests in the queue.
            if not reviewed and (not queue or self.budget - self.used <= self.confirmations + 1):
                reviewed = True
                queue = await self.final_review(queue + candidates, branches, tested, saved_key)
                queue.sort(key=priority)
            if not queue:
                break
            candidate = queue.pop(0)
            ov = self.with_runner(candidate["overrides"])
            key = repair_state.digest(ov)
            if key in self.tried or not self.supported(ov) or self.defer_retry(ov):
                continue
            fingerprint = saved_key(ov)
            if fingerprint in tested:
                continue
            tested.add(fingerprint)
            setup = investigation.installer_key(ov, self.original_runner, bool(self.seed))
            if "winetricks" in ov and setup in self.failed_installs:
                continue
            self.tried.add(key)
            run = await self.test(candidate["label"], ov)
            if failure := investigation.installer_failure(run):
                self.failed_installs.add(setup)
                self.report.setdefault("installer_failures", []).append(dict(
                    reason=failure, components=ov["winetricks"], trial=self.used))
                self.report["notes"].append("Prerequisite setup failed · " + failure)
                self.failed_keys.append(fingerprint)
                self.notebook.save(self.failed_keys, self.leads)
                continue
            version = ov.get("proton_version") if len(ov) == 1 else None
            if version and not lab.menu(run):
                versions.append((version, run))
            if lab.menu(run):
                reduced = self.with_runner(await self.reduce_setup(ov))
                confirmed = await self.confirm(candidate["label"], reduced)
                if not confirmed and reduced != ov and self.budget - self.used >= self.confirmations:
                    reduced = ov
                    confirmed = (lab.menu(await self.test(candidate["label"], ov))
                                 and await self.confirm(candidate["label"], ov))
                if confirmed:
                    if version and key in choices:
                        versions.append((version, run))
                        await self.narrow_regression(versions, choices)
                    winner = dict(candidate, overrides=ov) if reduced == ov else dict(label="Reduced setup", overrides=reduced)
                    break
                continue
            if run["outcome"] not in ("crashed", "exited", "symptom") and not run.get("stuck"):
                continue
            previous = self.focus
            actions = await self.inspect_failure(self.last_ev, run)
            same = investigation.same(previous, self.focus) and self.focus[0] != "unknown"
            self.report.setdefault("observations", []).append(dict(
                trial=self.used, failure=self.focus, repeated=same))
            more, fresh = await self.follow(self.last_ev)
            more[:0] = actions
            more.extend(candidate for candidate in fresh.get("generated", []) + fresh.get("generated_deep", [])
                        if candidate.get("effectiveness", 0) > 0 and candidate.get("overrides"))
            primary = self.report["primary_failure"]
            milestone = investigation.milestone(primary, self.focus, baseline, run, self.base_ev, self.last_ev)
            # Extra renderer events on an unchanged loader error are not evidence
            # for multi-setting combinations.
            if primary[0] != "loader" or not investigation.same(primary, self.focus):
                failed.append(run)
            discovery = milestone and milestone not in self.milestones
            if discovery:
                # Reconsider the whole remaining inventory on a changed diagnosis.
                queue.extend(candidates[10:])
                self.milestones.add(milestone)
                if self.adaptive:
                    self.budget = min(40, self.budget + 4)
                self.report.setdefault("branches", []).append(dict(trial=self.used, failure=self.focus))
                self.leads.append(fingerprint)
            else:
                self.failed_keys.append(fingerprint)
            if self.notebook.save(self.failed_keys, self.leads) is False:
                self.report["notes"].append("Could not save investigation progress.")
                self.notebook.context = None
            # Keep independent alternatives for a new failure even when the usual
            # rules supplied no new actions. Branches never contain persisted input.
            options = [a for a in more if self.supported(a["overrides"])]
            if discovery and len(branches) < 6:
                linked = sorted(candidates, key=lambda a: investigation.relevance(a, self.focus, self.report))
                options.extend(a for a in linked if investigation.relevance(a, self.focus, self.report) < 0)
                if not options:
                    options.extend(a for a in linked if saved_key(a["overrides"]) not in tested)
                branches[milestone] = (ov, options[:6])
            next_steps = []
            for action in options[:5]:
                addition = action["overrides"]
                if not self.supported(addition):
                    continue
                if discovery:
                    # Fresh evidence supersedes the initial advice for this specific option.
                    self.retry_advice.pop(repair_state.digest(addition), None)
                    combined = advanced.combine(ov, addition, self.entry)
                    if combined and self.supported(combined):
                        next_steps.append(dict(label="Follow the new error · " + action["label"],
                                               overrides=combined, combined=True))
                next_steps.append(action)
            queue[:0] = next_steps
            queue = list({saved_key(c["overrides"]): c for c in queue
                          if saved_key(c["overrides"]) not in tested}.values())
            await self.order_tests(queue)
            queue.sort(key=priority)
        if winner and set(winner["overrides"]) == {"proton_version"}:
            # Use the newest passing version inside the tested regression range.
            boundaries = lab.regression(versions)
            if boundaries:
                name = boundaries[0][0]
                key = repair_state.digest({"proton_version": name})
                if key in choices and lab.family(name) == lab.family(winner["overrides"]["proton_version"]):
                    winner = choices[key]
        return winner, lab.regression(versions)

    async def run(self, diagnosis, symptom, before):
        self.library.script_trial = self.eid
        try:
            status = await asyncio.to_thread(self.library.steam_overlay_status, self.eid)
            self.via_steam = self.steam or bool(status.get("ready") and status.get("use") and not status.get("add_only"))
            root = lab.root_of(self.entry)
            if self.scratch.resolve().is_relative_to(root.resolve()):
                raise ValueError("The trial directory must be outside the game.")
            self.scratch.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=self.scratch) as stage:
                self.stage = Path(stage)
                with ExitStack() as self.resources:
                    verdict = await self.investigate(diagnosis, symptom, before)
                if self.alternative and verdict["status"] == "fixed":
                    # A confirmed standalone layer (folders, asset, script, prefix) used this
                    # runner too. Keep its existing follow-up keys and rollback tracking.
                    await self.verify_source()
                    self.library.update(self.eid, proton_version=self.alternative.name)
                    self.core.play._expect_followup(self.eid, self.alternative.name, ["proton_version"])
                    self.entry = self.library.get(self.eid)
                    verdict["applied"].append("Selected " + self.alternative.name)
                    verdict.update(status="trying", verify_play=True)
                if verdict["status"] == "fixed" and symptom in {"crash_later", "load_save", "controller",
                                                               "online", "slow", "no_sound"}:
                    verdict.update(status="trying", verify_play=True,
                                   reason="Startup passed. Verify the original problem during gameplay.")
                if self.via_steam:
                    verdict["verify_play"] = True
                    verdict["steam_verify"] = True
                    if verdict["status"] == "fixed":
                        verdict.update(status="trying", verify_play=True)
                    verdict["reason"] = (verdict.get("reason", "") +
                        " Isolated tests use the shortcut’s underlying launch plan. Verify through Steam for Steam Input, overlay and sign-in.").strip()
                if self.report.get("observations"):
                    self.report["latest_failure"] = self.focus
                self.report.update(tests=self.used, budget=self.budget, api_blockers=sorted(self.blockers)[:20],
                                   skipped_deep=len(self.skipped_deep))
                if self.skipped_deep:
                    self.report["notes"].append(
                        f"Skipped {len(self.skipped_deep)} setups that failed in Deep on this configuration.")
                if self.notebook and verdict["status"] in ("fixed", "trying", "seen"):
                    self.notebook.clear()
                verdict.setdefault("hardware", self.hardware)
                verdict.setdefault("binary", self.binary)
                return verdict
        except (ValueError, InterruptedError) as exc:
            self.core.fixing._check_stop()
            raise SourceError(str(exc)) from exc
        finally:
            self.library.script_trial = None

    async def rebuild(self):
        prefix = self.library.prefix_dir(self.eid)
        if (not prefix.is_dir() or self.entry.launch_method not in ("auto", "proton", "steam")
                or not (self.alternative or self.library._proton_for(self.entry))
                or self.budget - self.used < self.confirmations):
            return
        cancel = self.core.fixing._trial_cancel
        self.guard()
        await asyncio.to_thread(self.check_tool, self.with_runner({}), cancel)
        await asyncio.to_thread(self.core.fixing._protect_saves, self.eid)
        tmp = self.resources.enter_context(tempfile.TemporaryDirectory(dir=prefix.parent))
        self.seed = Path(tmp) / "fresh"
        try:
            verbs = [row["verb"] for row in self.report["runtime"]]
            stamp = await asyncio.to_thread(recovery.build_prefix, self.library, self.eid, self.seed, verbs, cancel,
                                           **({"runner": self.alternative.name} if self.alternative else {}))
            if not lab.menu(await self.test("Fresh Proton environment")):
                self.pending_seed = (self.seed, stamp)
                return
            if not await self.confirm("Fresh prefix"):
                return
            await self.verify_source()
            backup = await asyncio.to_thread(recovery.promote, self.library, self.eid, self.seed, stamp, cancel)
            self.report["previous_prefix"] = backup.name
            return True
        finally:
            self.seed = None
    async def menu_choices(self, diagnosis, verdict):
        """When the baseline also passes, the player selects which verified change to try."""
        choices = await self.candidates(diagnosis, self.library._proton_for(self.entry))
        wanted = getattr(self.core.fixing, "_menu_choice", "")
        family = ("clean:",) if self.symptom == "settings" else ("disable:", "mods:", "toggle:no-game-dlls")
        offers = []
        options = [c for c in choices.values() if (c.get("gen_id") or "").startswith(family)
                   and not set(c["overrides"]) - {"edits", "compat", "launch_args"}]
        if not wanted:
            await self.review_retries(options)
        for choice in options:
            if self.budget - self.used < self.confirmations:
                break
            gen = choice.get("gen_id") or ""
            ov = choice["overrides"]
            def identity():
                files = [lab.digest(Path(edit["path"]), self.core.fixing._trial_cancel) for edit in ov.get("edits", [])]
                return repair_state.digest([self.binary, self.build, self.environment, self.symptom, gen, ov, files,
                                            repairs.launch_settings(self.entry)])
            key = await asyncio.to_thread(identity)
            if wanted and key != wanted:
                continue
            run = await self.test(choice["label"], ov)
            if not lab.menu(run) or not await self.confirm(choice["label"], ov):
                continue
            if await asyncio.to_thread(identity) != key:
                raise SourceError("The tested files changed. Run the check again.")
            if wanted:
                await self.verify_source()
                verdict["applied"].append(await self.core.fixing.apply_trial(self.eid, ov, gen))
                return dict(verdict, status="trying", kept=choice["label"], verify_play=True,
                            checked="repeated menu checks", reason="Check the change in gameplay.")
            offers.append(dict(key=key, label=choice["label"]))
        reason = ("The original setup and these changes reached the menu. Choose one to try in gameplay."
                  if offers else "No matching change passed repeated startup checks. Your settings were kept.")
        return dict(verdict, status="seen", menu_choices=offers, reason=reason)

    async def investigate(self, diagnosis, symptom, before):
        self.symptom = symptom
        records = self.core._extraction_records(self.eid)
        checked, changes, notes = 0, {}, []
        if records:
            checked, changes, notes = await asyncio.to_thread(
                lab.references, self.entry, records, await self.core.entry_password(self.eid),
                self.core.settings.settings.unrar_tool or None, self.core.fixing._trial_cancel, self.scratch,
                self.stage, self.staged)
        self.differences = changes
        report = dict(hashed=checked, differences=list(changes), notes=notes, timeline=self.events)
        self.report = report
        notes.extend(await asyncio.to_thread(lab.filesystem, self.entry, self.core.fixing._trial_cancel))
        mods = await asyncio.to_thread(lab.plugins, self.entry)
        suspect_mods, issues = await asyncio.to_thread(lab.dependencies, self.entry, mods)
        notes.extend(issues)
        report["symptom"] = symptom
        report["gameplay"] = getattr(self.core.fixing, "_observed", [])
        if symptom == "load_save":
            report["save_copies"] = await asyncio.to_thread(recovery.save_candidates, self.library, self.entry,
                                                            self.core.fixing._trial_cancel)
        report["skipped"] = self.rejected
        report["reliability"] = self.reliability
        self.binary = await asyncio.to_thread(lab.digest, Path(self.entry.executable), self.core.fixing._trial_cancel)
        hardware = await asyncio.to_thread(repair_state.hardware)
        self.hardware = repair_state.digest(hardware)
        self.environment = await asyncio.to_thread(advanced.environment, self.library, self.entry)
        report["environment"] = self.environment

        def scope(key):
            return crowd.scope(self.binary, (self.entry.release or {}).get("version"), hardware, symptom, key)
        self.scope = scope
        self.previous = ""
        inventory = await asyncio.to_thread(game_profiles.inventory, self.entry, mods)
        from ezgd.library import repair_reports
        history = await asyncio.to_thread(repair_reports.load, self.core.fixing._attempts_path())
        recent = [row for row in history if row.get("entry") == self.eid][-20:]
        for row in reversed(recent):
            if row.get("environment") and row.get("symptom") == symptom:
                report["changes"] = advanced.drift(row["environment"], self.environment)
                old = row.get("game_profile") or {}
                for field in ("modules", "mods"):
                    if old.get(field) and old[field] != inventory[field]:
                        report["changes"].append(field)
                if report["changes"]:
                    notes.append("Changed since the last check · " + ", ".join(report["changes"]))
                break
        for row in reversed(recent):
            if (row.get("hardware") == self.hardware and row.get("symptom") == symptom and row.get("trial_setup")):
                if (row.get("confirmed_setup") and row.get("player") is True and not row.get("rolled_back")
                        and not row.get("observed_issues") and row.get("automatic") is not False):
                    self.previous = row["trial_setup"]
                    report["profile"] = ("same build" if row.get("binary") == self.binary and
                                         row.get("build") == self.build else "changed build, retesting")
                break
        verdict = dict(before=before, applied=self.core.fixing._repair_applied, findings=diagnosis["findings"][:5],
                       analysis=report, status="not_fixed", kept=None)
        intermittent = (symptom in {"crash_later", "random_quit"} or self.library.trial_watch or
                        any("crash" in row.get("observed_issues", []) for row in recent[-3:]))
        if intermittent:
            self.confirmations = max(4, self.confirmations)
        alternatives = await asyncio.to_thread(self.alternatives)
        if alternatives is not None:
            base = await self.recover_runner(alternatives, diagnosis, verdict)
            if "status" in base:
                return base
        else:
            base = await self.test("Reproduce in an isolated installation")
        if intermittent or report.get("changes") or report.get("profile", "").startswith("changed"):
            for _ in range(2 if intermittent else 1):
                if not lab.menu(base):
                    break
                base = await self.test("Repeat the current setup to check reliability")
        self.original_error = self.evidence
        # Match the symptom after baseline detection. Keep advice local to this investigation.
        context = await asyncio.to_thread(deep_history.trial_context, self.library, self.entry)
        self.deep_failures = deep_history.failures(history, self.eid, self.core.fixing._attempt_symptom, context, self.build)
        self.baseline = {k: base[k] for k in ("outcome", "picture", "progress", "exit_code") if k in base}
        if not lab.menu(base):
            self.blockers.update(proton_checks.stubs(self.original_error))
        report["api_trials"] = self.api_trials
        report["api_blockers"] = sorted(self.blockers)[:20]
        self.base_ev = self.last_ev
        self.focus = investigation.signature(self.base_ev, base)
        self.focus_ev = self.base_ev
        report["primary_failure"] = self.focus
        stamp = await asyncio.to_thread(investigation.context_key, context, symptom, self.focus,
                                        inventory, self.library.prefix_dir(self.eid), self.binary)
        self.notebook = investigation.Notebook(self.core.fixing._state_file(self.eid, "investigation"), stamp)
        if self.notebook.changed:
            notes.append("The game, failure or available repairs changed. Reconsidering earlier tests.")
        elif self.notebook.failed or self.notebook.promising:
            report["resumed"] = len(self.notebook.failed) + len(self.notebook.promising)
            notes.append("Resuming the previous investigation after checking startup again.")
        base_source = self.last_source
        self.set_profile(inventory, history)
        if "save-write" in report["gameplay"]:
            notes.append("Save writes failed during play. Check free space and save folder permissions.")
        if "level-load" in report["gameplay"]:
            notes.append("A level failed to load during play. Recheck the affected level after repair.")
        if "video-playback" in report["gameplay"]:
            notes.append("Video playback failed during play. Verify the same cutscene before confirming.")
        pad_choices = []
        if symptom == "controller":
            status = await asyncio.to_thread(self.library.controller_status, self.eid)
            self.steam_pad = bool(status.get("valve") or status.get("profile") == "steam")
            pad_choices = advanced.controller_choices(self.entry, status, base.get("probe") or {})
            report["controller"] = {"missing_layout": not status.get("options"), "virtual": status.get("pads", 0),
                                    "steam_input": self.steam_pad}
        if (self.via_steam and symptom == "controller" and base.get("picture") == "menu"
                and (base.get("probe") or {}).get("cause") in ("none-seen", "lost-handle", "not-seen")):
            return dict(verdict, status="seen", reason="Steam must start this game to check its controller layout.")
        if symptom in probes.PROBED and base.get("probe"):
            answer = await self.core.investigator._symptom_answer(self.eid, symptom, base)
            if answer:
                return dict(verdict, **answer)
        if lab.menu(base):
            if self.late:
                await self.candidates(diagnosis, self.library._proton_for(self.entry))
                late = await self.core.investigator._fix_late_crash(self.eid, self.late, symptom, self.step, before, lab=self)
                return dict(late, analysis=report)
            if symptom in ("settings", "mods"):
                return await self.menu_choices(diagnosis, verdict)
            difference = await asyncio.to_thread(self.core.investigator._real_start_difference, self.eid, base)
            if self.via_steam and difference and difference.get("fix"):
                return dict(verdict, status="seen", reason="The isolated start passed. Check the actual Steam session "
                            "before changing overlay or controller settings.")
            if difference and difference.get("fix"):
                await self.verify_source()
                message = await self.core.fixing.apply_fix(self.eid, *difference["fix"])
                verdict["applied"].append(message)
                return dict(verdict, status="changed", reason=difference["text"])
            if symptom in ("load_save", "crash_later"):
                return dict(verdict, status="seen", verify_play=True,
                            reason="Startup passed. Reproduce the problem in gameplay for a targeted repair.")
            return dict(verdict, status="changed" if verdict["applied"] else "seen",
                        reason=(difference or {}).get("text") or "The original setup reached the menu.")
        if getattr(self.core.fixing, "_menu_choice", ""):
            return dict(verdict, reason="Startup changed. Run a new diagnosis before keeping a change.")
        if base["outcome"] not in ("crashed", "symptom", "exited") and not base.get("stuck"):
            return dict(verdict, reason="Could not reproduce a game failure.")
        self.initial, fresh = await self.follow(self.base_ev)
        self.core.fixing._pattern = repair_planner.pattern(self.entry, symptom, fresh["findings"])
        if self.core.fixing._pattern:
            for key in ("generated", "generated_deep"):
                fresh[key] = repair_planner.rank_generated(fresh.get(key, []), history, self.core.fixing._pattern)
        profile = await asyncio.to_thread(advanced.hardware_profile)
        self.initial[:0] = pad_choices + advanced.hardware_options(self.entry, symptom, self.original_error, profile)
        if self.symptom == "load_save":
            report["save_problem"] = "Save files are preserved. Verify loading the affected slot during play."
        diagnosis = dict(diagnosis, findings=fresh["findings"] + diagnosis["findings"],
                         generated=fresh.get("generated", []) + diagnosis.get("generated", []),
                         generated_deep=fresh.get("generated_deep", []) + diagnosis.get("generated_deep", []))
        report.update(await asyncio.to_thread(proton_checks.scan, self.entry, self.library.prefix_dir(self.eid),
                                              self.alternative or self.library._proton_for(self.entry), self.original_error))
        if not anticheat.classify(self.original_error):
            reviews = proton_checks.proposals(report, self.blockers)
            if reviews:
                report["proton_review"] = reviews
                for review in reviews:
                    if review["symbol"] == repair_research.AUDIO:
                        ref = await self.core.brain.reference(review["symbol"])
                        if ref:
                            report.setdefault("references", []).append(ref.url + "#" + ref.anchor)
                            review["test"] += " " + ref.fact
                notes.append("EZ-Proton developer review · " + reviews[0]["symbol"] + " · " + reviews[0]["change"])
        prefix = self.library.prefix_dir(self.eid)
        from ezgd.platform.proton import prefix_ready
        self.first_launch = bool((self.alternative or self.library._proton_for(self.entry)) and not prefix_ready(prefix)
                                 and self.entry.executable.lower().endswith(".exe")
                                 and self.entry.launch_method in ("auto", "proton", "steam"))
        if self.first_launch:
            self.need_detail = True
            prerequisites = proton_checks.runtimes(report)
            plan = prerequisites["overrides"].copy() if prerequisites and shutil.which("winetricks") else {}
            for option in self.initial:
                if option["overrides"].get("registry") and self.supported(option["overrides"]):
                    plan["registry"] = option["overrides"]["registry"]
                    break
            if plan:
                self.initial.insert(0, dict(label="Recreate first-run prerequisites", overrides=plan))
            report["notes"].append("Testing first-run initialization in a disposable Proton prefix.")
        env, dirs = recovery.windows_options(self.entry, self.original_error, prefix)
        self.initial[:0] = env
        if dirs and prefix.is_dir() and (self.alternative or self.library._proton_for(self.entry)):
            self.profile_dirs = dirs
            try:
                if lab.menu(await self.test("Missing Windows folders")) and await self.confirm("Verify folders"):
                    await self.verify_source()
                    recovery.directories(prefix, dirs)
                    verdict["applied"].append("Restored Windows profile folders")
                    self.core.play._expect_followup(self.eid, "Windows profile folders")
                    return dict(verdict, status="fixed", kept="Profile folders", checked="repeated menu checks")
                self.pending_dirs = dirs
            finally:
                self.profile_dirs = []
        if self.staged:
            self.restoring = True
            try:
                if lab.menu(await self.test("Restore damaged assets in the copy")) and await self.confirm("Verify assets"):
                    await self.trim_assets({})
                    await self.verify_source()
                    backup = await asyncio.to_thread(recovery.publish_files, Path(self.entry.install_path),
                                                     changes, self.staged, self.core.fixing._trial_cancel)
                    report["asset_backup"] = backup.name
                    verdict["applied"].append("Restored verified game assets")
                    self.core.play._expect_followup(self.eid, "restored assets", ["repair_files"])
                    return dict(verdict, status="fixed", kept="Restored assets", checked="repeated menu checks")
                self.pending_files = True
            finally:
                self.restoring = False
        expected = {f["fix"]["value"] for f in diagnosis["findings"]
                    if (f.get("fix") or {}).get("kind") == "script_patch"}
        if self.plans and symptom in ("", "no_start", "black_screen", "freeze", "loading"):
            backup = await self.script_test(expected or {p.token for p in self.plans}, base if expected else None)
            if backup:
                before["script_backup"] = backup
                verdict["applied"].append("Repaired game scripts")
                self.core.play._expect_followup(self.eid, "a script repair", ["script_patch"])
                return dict(verdict, status="fixed", kept="Verified script repair", checked="repeated menu checks")
        if (base_source and not lab.menu(base) and not anticheat.mentioned(self.original_error)
                and symptom in ("", "no_start", "black_screen", "freeze", "loading")):
            backup = await script_lab.investigate(self, base_source)
            if backup:
                before["script_backup"] = backup
                verdict["applied"].append("Repaired a Python script")
                self.core.play._expect_followup(self.eid, "a verified script change", ["script_patch"])
                return dict(verdict, status="fixed", kept="Verified Python repair", checked="repeated menu checks")
        configs = list(engine_repairs.preferences(self.entry, changes, self.original_error))
        if len(configs) == 1 and symptom in ("", "no_start", "black_screen", "freeze", "loading"):
            backup = await self.config_test(configs[0])
            if backup:
                before["script_backup"] = backup
                verdict["applied"].append("Reconstructed preferences")
                self.core.play._expect_followup(self.eid, "a preferences repair", ["script_patch"])
                return dict(verdict, status="fixed", kept="Reconstructed preferences", checked="repeated menu checks")
            self.pending_patches.append(configs[0])
        conflict = await self.isolate(suspect_mods) if suspect_mods and suspect_mods != mods else None
        if not conflict and self.budget - self.used > self.confirmations:
            conflict = await self.isolate(mods)
        if conflict:
            report["conflict"] = conflict
            report["conflict_hash"] = await asyncio.to_thread(recovery.mod_signature, self.entry, conflict)
            report["build"] = self.build
            return dict(verdict, reason="The menu returned without these add-ons. Review them before disabling: "
                        + ", ".join(conflict))
        # Changes with a trial representation must be proven in the copy. Reuse the
        # regular automatic repair policy for structural actions without one.
        tested = {"set_overrides", "winetricks", "enable_fix", "launch_args", "set_executable", "restore_setup"}
        structural = [f for f in diagnosis["findings"] if (f.get("fix") or {}).get("kind")
                      in self.core.fixing.AUTO_FIX_KINDS and f["fix"]["kind"] not in tested]
        if self.alternative:
            # Prefix operations must go through rebuild with the verified runner.
            structural = [f for f in structural if f["fix"]["kind"] not in ("repair_prefix", "separate_prefix")]
        if structural and not self.plans:
            previous = len(verdict["applied"])
            await self.core.fixing._auto_repair(self.eid, structural, verdict["applied"], self.step, "Repairing")
            if len(verdict["applied"]) > previous:
                for prior in self.deep_failures.values():
                    prior["setup"] = "changed after structural repair"
                self.entry = self.library.get(self.eid)
                self.build = repair_state.build(self.entry)
                self.binary = await asyncio.to_thread(lab.digest, Path(self.entry.executable), self.core.fixing._trial_cancel)
                base = await self.test("Verify structural repairs")
                if lab.menu(base) and await self.confirm("Structural repairs"):
                    return dict(verdict, status="fixed", kept="Structural repairs", checked="repeated menu checks")
                self.base_ev, self.original_error = self.last_ev, self.evidence
                report["primary_failure"] = investigation.signature(self.base_ev, base)
                self.loader_cache.clear()
                self.failed_installs.clear()
                # Earlier experiments no longer describe the repaired installation.
                self.notebook = investigation.Notebook(self.notebook.path, None)
                self.baseline = {k: base[k] for k in ("outcome", "picture", "progress", "exit_code") if k in base}
                self.environment = await asyncio.to_thread(advanced.environment, self.library, self.entry)
                mods = await asyncio.to_thread(lab.plugins, self.entry)
                self.set_profile(await asyncio.to_thread(game_profiles.inventory, self.entry, mods), history)
                self.tried.clear()
                self.initial, diagnosis = await self.follow(self.last_ev)
                report.update(await asyncio.to_thread(proton_checks.scan, self.entry, prefix,
                                                      self.alternative or self.library._proton_for(self.entry), self.original_error))
        prefix_issue = any("prefix" in f.get("key", "") for f in diagnosis["findings"])
        rebuilt = False
        if prefix_issue:
            try:
                rebuilt = await self.rebuild()
            except (ValueError, OSError) as exc:
                self.core.fixing._check_stop()
                report["notes"].append(f"Prefix reconstruction skipped · {exc}")
        if rebuilt:
            verdict["applied"].append("Rebuilt Proton prefix")
            self.core.play._expect_followup(self.eid, "replacement prefix", ["repair_prefix"])
            return dict(verdict, status="fixed", kept="Rebuilt prefix", checked="repeated menu checks")
        if verdict["applied"]:
            self.pending_files, self.pending_patches, self.pending_dirs = False, [], []
            self.deferred = []
        winner, report["regressions"] = await self.layered_settings(diagnosis, base)
        if not winner:
            observations = report.get("observations", ())
            repeated = sum(r["repeated"] for r in observations)
            if repeated:
                report["notes"].insert(0, f"The same failure returned in {repeated} follow-up tests.")
            if (self.failed_keys or self.leads) and self.notebook.save(self.failed_keys, self.leads):
                report["notes"].insert(0, "The next check will review this evidence and prioritize unused tests.")
            if verdict["applied"]:
                return dict(verdict, status="changed", reason="Repairs were applied but startup is still unconfirmed.")
            if report.get("loader_errors") or self.focus[0] == "loader":
                # Keep a confirmed recurring load failure distinct from secondary crashes.
                loads = (self.loader_cache.get(report["primary_failure"][1]) or
                         self.loader_cache.get(self.focus[1]) or self.report.get("load_failures"))
                if loads:
                    self.report["load_failures"] = loads
                    secondary = (" A different failure also appeared during testing." if report.get("branches") else "")
                    return dict(verdict, reason=proton_checks.load_reason(loads) + secondary +
                                f" No verified repair after {self.used} isolated tests.")
            if report.get("installer_failures"):
                failure = report["installer_failures"][-1]
                return dict(verdict, reason="A prerequisite could not be tested · " +
                            ", ".join(failure["components"]) + " · " + failure["reason"])
            if self.blockers:
                calls = ", ".join(sorted(self.blockers)[:4])
                repeated = {t["build"] for t in self.api_trials if self.blockers.intersection(t["calls"])}
                reason = (f"Windows API failure in {len(repeated)} tested runner(s) · {calls}. "
                          "No verified workaround. Retest after a Proton update or report the call and affected builds upstream.")
                return dict(verdict, reason=reason)
            return dict(verdict, reason="No confirmed repair in the tested setups.")
        winner = dict(winner, overrides=self.with_runner(winner["overrides"]))
        if self.layers:
            await self.trim_layers(winner["overrides"])
            if self.restoring:
                await self.trim_assets(winner["overrides"])
            report["retained"] = self.layers
        self.guard()
        await asyncio.to_thread(self.check_tool, winner["overrides"], self.core.fixing._trial_cancel)
        await self.verify_source()
        if winner["overrides"] and not self.supported(winner["overrides"]):
            raise SourceError("The tested paths or settings changed. Run the check again.")
        if not self.layers and not winner["overrides"]:
            return dict(verdict, status="seen", reason="The original setup now starts without a change.")
        self.core.fixing._trial_setup = repair_state.digest(winner["overrides"])
        if not self.layers:
            verdict["recipe"] = self.recipe
        if (not self.layers and self.core.settings.settings.share_knowledge
                and self.core.settings.settings.share_super_deep_outcomes):
            verdict["scope"] = self.scope(self.core.fixing._trial_setup)
        script = None
        if self.patches:
            if "executable" in winner["overrides"]:
                return dict(verdict, reason="Retest the script change with the new executable selected.")
            script = await self.commit_patches()
        with ExitStack() as undo:
            if script:
                undo.callback(script_repair.restore,
                              script_repair.backup_dir(self.core.paths.data, self.eid) / script, self.entry)
            if self.restoring:
                root = Path(self.entry.install_path)
                backup = await asyncio.to_thread(recovery.publish_files, root, changes, self.staged,
                                                 self.core.fixing._trial_cancel)
                undo.callback(recovery.undo_files, root, backup, self.staged)
                report["asset_backup"] = backup.name
            if self.seed:
                backup = await asyncio.to_thread(recovery.promote, self.library, self.eid, self.seed,
                                                 self.pending_seed[1], self.core.fixing._trial_cancel)
                undo.callback(recovery.undo_prefix, prefix, backup)
                report["previous_prefix"] = backup.name
            if self.profile_dirs:
                recovery.directories(prefix, self.profile_dirs)
            if winner["overrides"]:
                message = await self.core.fixing.apply_trial(self.eid, winner["overrides"], winner.get("gen_id"))
            else:
                message = "Combined repairs"
                self.core.play._expect_followup(self.eid, message)
            undo.pop_all()
        verdict["applied"].extend(self.layers)
        if script:
            before["script_backup"] = script
            verdict["applied"].append("Repaired game scripts")
        verdict["applied"].append(message)
        if self.first_trace and not self.layers:
            try:
                self.core.investigator._remember(self.first_trace, diagnose.engine_of(Path(self.entry.executable)), self.entry.title,
                                    [], winner["overrides"], [winner["label"]])
            except OSError:
                report["notes"].append("Could not update local crash memory.")
        return dict(verdict, status="fixed" if not self.alternative and symptom in ("", "no_start", "black_screen", "loading") else "trying",
                    kept=winner["label"], checked="repeated menu checks")
