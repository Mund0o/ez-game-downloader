"""Bounded, local Super Deep investigation. Only called behind the release gate."""
from __future__ import annotations

import asyncio
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ezgd.library import advanced, crowd, engine_repairs, proton_checks, repair_state, repairs, script_repair, trial_lab as lab
from ezgd.library import diagnose, environment_repair as recovery, probes, repair_planner
from ezgd.sources.base import SourceError


def safe_args(args):
    return (isinstance(args, str) and len(args) <= 2048
            and bool(re.fullmatch(r"[\w .,:=+%-]*", args))
            and args.count("%command%") <= 1
            and not re.search(r"(?i)(?:LD_|WINEPREFIX|PATH=|STEAM_COMPAT_|PRELOAD|DLLPATH|__GL_)", args)
            and all(re.fullmatch(r"(?:(?:PROTON|DXVK|VKD3D|RENPY|DOORSTOP)_[A-Z_0-9]+|LANG|LC_ALL)=[\w.,:+=-]+", part)
                    for part in args.partition("%command%")[0].split() if "%command%" in args))


@dataclass(frozen=True)
class Limits:
    launches: int = 24
    edits: int = 6
    confirmations: int = 2

    def __post_init__(self):
        if not (3 <= self.launches <= 40 and 1 <= self.edits <= 10 and 2 <= self.confirmations <= 5):
            raise ValueError("Invalid Super Deep test limits.")


class Session:
    def __init__(self, core, entry, step, limits=None):
        core._require_super_deep()
        if entry.launch_method == "steam" or not safe_args(entry.launch_args or ""):
            raise SourceError("Super Deep requires a direct launch without shell wrappers or external paths.")
        self.core, self.library, self.entry = core, core.library, entry
        self.eid, self.step = entry.id, step
        if limits is None:
            options = repair_state.read(core.paths.data / "diagnosis" / "super-deep.json")
            try:
                limits = Limits(**{k: options[k] for k in ("launches", "edits", "confirmations")
                                   if type(options.get(k)) is int})
            except ValueError as exc:
                raise SourceError(str(exc)) from exc
        self.limits = limits
        self.default_tool = core.settings.settings.proton_version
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
        self.late = None
        self.symptom = ""
        self.steam_pad = False
        self.first_trace = None
        self.used_detail = self.need_detail = False
        self.deferred = []
        self.tried = set()
        self.profile_dirs = []
        self.seed = None
        self.staged = {}
        self.restoring = False

    def guard(self):
        self.core._require_super_deep()
        self.core._check_stop()
        current = self.library.get(self.eid)
        if (self.library.is_running(self.eid) or current.install_path != self.entry.install_path
                or current.launch_method != self.entry.launch_method
                or self.core.settings.settings.proton_version != self.default_tool
                or repair_state.build(current) != self.build
                or repairs.launch_settings(current) != repairs.launch_settings(self.entry)):
            raise SourceError("The game started or changed during testing. Run Diagnose again.")

    def check_tool(self, overrides, cancel):
        if self.entry.launch_method not in ("auto", "proton") or not self.entry.executable.lower().endswith(".exe"):
            return
        name = overrides.get("proton_version") or self.entry.proton_version or self.default_tool
        tool = self.library._proton_named(self.entry, name)
        if name and (not tool or tool.name != name):
            raise ValueError("Selected Proton build is unavailable.")
        if tool and not proton_checks.allowed(self.library, tool, self.pins, cancel):
            raise ValueError("Super Deep needs an installed Steam Proton build or a pinned custom build.")

    def launch(self, eid, cand, n, cancel, **kw):
        if self.used >= self.limits.launches:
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
            trial._profile_dirs = self.profile_dirs
            if self.seed:
                trial._recovery_prefix = self.seed
            if self.need_detail and not self.used_detail and cand["overrides"]:
                kw["deep"] = True
                self.used_detail = True
            run = self.library.run_trial(eid, cand, n, cancel, trial_entry=trial, **kw)
            lab.check_cancel(cancel)
            ev = self.library.trial_evidence.get(eid, {}).get(n, {})
            self.last_ev = dict(ev)
            self.last_ev["extra"] = (ev.get("extra") or "") + "\n" + (ev.get("graphics") or "")
            self.evidence = "\n".join((ev.get(k) or "")[-96000:] for k in ("text", "extra", "graphics"))
            self.events.append(ev.get("timeline") or lab.timeline(ev))
            self.repeated = script_repair.recurs(trial, self.patches, ev)
            self.plans = script_repair.trial_plans(trial, ev)
            return run

    async def test(self, label, overrides=None):
        self.guard()
        self.step("Testing", "running", label)
        n = len(self.core._trial_log) + 1
        cand = dict(label=label, overrides=overrides or {})
        try:
            result = await self.core._test_setup(self.eid, cand, n, self.core._trial_cancel, lab=self)
        except InterruptedError:
            self.core._check_stop()
            raise
        self.guard()
        if overrides and self.patches and (self.plans or self.repeated) and lab.menu(result):
            result.update(outcome="symptom", detail="A script error persisted at the menu.")
        if overrides and result.get("outcome") == "error":
            return result
        if (not result.get("comparable", True) or result.get("rejected")
                or not self.library.trial_evidence.get(self.eid, {}).get(n)):
            raise SourceError("The test could not reproduce the original environment.")
        sample = self.reliability.setdefault(repair_state.digest(
            [overrides, self.disabled, self.restoring, bool(self.seed), [p.token for p in self.patches]]), {"passes": 0, "tests": 0})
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
            current = await asyncio.to_thread(lab.digest, Path(self.entry.executable), self.core._trial_cancel)
            if current != self.binary:
                raise ValueError("The executable changed during verification.")
        self.guard()

    async def commit_patches(self):
        await self.verify_source()
        tx = script_repair.Transaction(self.core.paths.data, self.entry, self.core._attempt)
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
            self.disabled = group
            return lab.menu(await self.test(f"Test without {len(group)} add-on(s)"))
        try:
            if mods and await passes(mods):
                self.disabled = await lab.minimize(mods, passes)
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
        if renderer := engine_repairs.renderer(self.entry, self.evidence):
            options.insert(0, renderer)
        return options, current

    async def candidates(self, diagnosis, current):
        generated = diagnosis.get("generated", []) + diagnosis.get("generated_deep", [])
        choices = self.library.trial_candidates(self.eid, diagnosis["findings"], generated, deep=True)
        tools = self.tools
        if current:
            tools.add(current.name)
        if self.entry.launch_method in ("auto", "proton") and self.entry.executable.lower().endswith(".exe"):
            for tool in self.library.protons():
                if tool != current and await asyncio.to_thread(proton_checks.allowed, self.library, tool,
                                                              self.pins, self.core._trial_cancel):
                    tools.add(tool.name)
                    choices.append(dict(label=f"Test {tool.name}", overrides={"proton_version": tool.name}))

        runtime = proton_checks.runtimes(self.report) if self.report.get("runtime") else None
        if runtime and shutil.which("winetricks"):
            choices.insert(0, runtime)
        choices = engine_repairs.specific(self.entry, self.original_error, self.symptom, choices, current) + choices
        result = {}
        for choice in choices:
            ov = choice["overrides"]
            if self.supported(ov):
                result.setdefault(repair_state.digest(ov), choice)
        return result

    async def reduce_setup(self, ov):
        """Try removing individual settings, preserving everything the player already had."""
        original = self.entry.compat_config.to_dict()
        parts = []
        for key, value in ov.items():
            if key == "compat":
                for k, v in value.items():
                    if k in ("fixes", "options") and set(original[k]) <= set(v):
                        parts.extend((k, item) for item in v if item not in original[k])
                    elif v != original.get(k):
                        parts.append(("compat", (k, v)))
            elif key == "winetricks":
                parts.extend((key, verb) for verb in value)
            else:
                parts.append((key, value))

        def assemble(group):
            result = {}
            for key, value in group:
                if key == "winetricks":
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
            if self.limits.launches - self.used < self.confirmations:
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
        while self.used + self.confirmations <= self.limits.launches:
            boundaries = lab.regression(versions)
            if not boundaries:
                break
            lower, upper = map(lab.version, boundaries[0])
            between = sorted((name for name in available - tested if lab.version(name)
                              and lower < lab.version(name) < upper), key=lab.version)
            if not between:
                break
            name = between[len(between) // 2]
            tested.add(name)
            ov = {"proton_version": name}
            run = await self.test("Narrow the regression with " + name, ov)
            if not lab.menu(run) or await self.confirm("Confirm " + name, ov):
                versions.append((name, run))

    async def settings(self, diagnosis, baseline):
        current = self.library._proton_for(self.entry)
        versions = [(current.name, baseline)] if current else []
        choices = await self.candidates(diagnosis, current)
        for action in reversed(self.initial):
            if self.supported(action["overrides"]):
                key = repair_state.digest(action["overrides"])
                choices = {key: action, **choices}
        candidates = list(choices.values())
        if self.report["unimplemented"] or self.report["api_gaps"]:
            candidates.sort(key=lambda c: "proton_version" not in c["overrides"])
        if self.core._crowd_on() and self.core.settings.settings.share_super_deep_outcomes:
            from ezgd.core import crowd_keys
            rates = await asyncio.to_thread(crowd.signed_rates, self.core._crowd_file(), crowd_keys.SIGN_KEY)
            scores = {}
            for key, choice in choices.items():
                if sample := rates.get(self.scope(key)):
                    passed, total = sample
                    self.report.setdefault("community", {})[key] = {"passed": passed, "total": total}
                    scores[key] = (passed + 2) / (total + 4)
            candidates.sort(key=lambda c: -scores.get(repair_state.digest(c["overrides"]), 0.5))
        votes = advanced.recipes(self.core.paths.data, self.recipe)
        candidates.sort(key=lambda c: -votes.get(repair_state.digest(c["overrides"]), 0))
        if self.previous in choices:
            candidates.insert(0, candidates.pop(candidates.index(choices[self.previous])))
        failed = []
        winner = None
        queue = candidates[:10]
        combinations = False
        while self.limits.launches - self.used >= self.confirmations:
            if not queue and not combinations:
                combinations = True
                queue = (self.library.combine_candidates(failed)[:3] + repair_planner.triples(failed)
                         + candidates[10:])
            if not queue:
                break
            candidate = queue.pop(0)
            ov = candidate["overrides"]
            key = repair_state.digest(ov)
            if key in self.tried or not self.supported(ov):
                continue
            self.tried.add(key)
            run = await self.test(candidate["label"], ov)
            version = ov.get("proton_version") if len(ov) == 1 else None
            if version and not lab.menu(run):
                versions.append((version, run))
            if lab.menu(run):
                reduced = await self.reduce_setup(ov)
                if await self.confirm(candidate["label"], reduced):
                    if version and key in choices:
                        versions.append((version, run))
                        await self.narrow_regression(versions, choices)
                    winner = candidate if reduced == ov else dict(label="Reduced setup", overrides=reduced)
                    break
                continue
            if run["outcome"] not in ("crashed", "exited", "symptom") and not run.get("stuck"):
                continue
            failed.append(run)
            more, fresh = await self.follow(self.last_ev)
            more.extend(candidate for candidate in fresh.get("generated", [])
                        if candidate.get("effectiveness", 0) > 0 and candidate.get("overrides"))
            if not more:
                continue
            # A new symptom after progress can require retaining the preceding changes.
            progress = len(run.get("progress", [])) > len(baseline.get("progress", []))
            next_steps = []
            for action in more[:5]:
                addition = action["overrides"]
                if not self.supported(addition):
                    continue
                if progress or self.last_ev.get("text") != self.base_ev.get("text"):
                    combined = advanced.combine(ov, addition, self.entry)
                    if combined and self.supported(combined):
                        next_steps.append(dict(label="Follow the new error · " + action["label"],
                                               overrides=combined, combined=True))
                next_steps.append(action)
            queue[:0] = next_steps
        if winner and set(winner["overrides"]) == {"proton_version"}:
            # Use the newest passing version inside the tested regression range.
            boundaries = lab.regression(versions)
            if boundaries:
                name = boundaries[0][0]
                winner = choices[repair_state.digest({"proton_version": name})]
        return winner, lab.regression(versions)

    async def run(self, diagnosis, symptom, before):
        self.library.script_trial = self.eid
        try:
            root = lab.root_of(self.entry)
            if self.scratch.resolve().is_relative_to(root.resolve()):
                raise ValueError("The trial directory must be outside the game.")
            self.scratch.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=self.scratch) as stage:
                self.stage = Path(stage)
                verdict = await self.investigate(diagnosis, symptom, before)
                if verdict["status"] == "fixed" and symptom in {"crash_later", "load_save", "controller",
                                                               "online", "slow", "no_sound"}:
                    verdict.update(status="trying", verify_play=True,
                                   reason="Startup passed. Verify the original problem during gameplay.")
                verdict.setdefault("hardware", self.hardware)
                verdict.setdefault("binary", self.binary)
                return verdict
        except (ValueError, InterruptedError) as exc:
            self.core._check_stop()
            raise SourceError(str(exc)) from exc
        finally:
            self.library.script_trial = None

    async def rebuild(self):
        prefix = self.library.prefix_dir(self.eid)
        if (not prefix.is_dir() or self.entry.launch_method not in ("auto", "proton")
                or not self.library._proton_for(self.entry)
                or self.limits.launches - self.used < self.confirmations):
            return
        cancel = self.core._trial_cancel
        self.guard()
        await asyncio.to_thread(self.check_tool, {}, cancel)
        await asyncio.to_thread(self.core._protect_saves, self.eid)
        with tempfile.TemporaryDirectory(dir=prefix.parent) as tmp:
            self.seed = Path(tmp) / "fresh"
            try:
                verbs = [row["verb"] for row in self.report["runtime"]]
                stamp = await asyncio.to_thread(recovery.build_prefix, self.library, self.eid, self.seed, verbs, cancel)
                if not lab.menu(await self.test("Fresh Proton environment")) or not await self.confirm("Fresh prefix"):
                    return
                await self.verify_source()
                backup = await asyncio.to_thread(recovery.promote, self.library, self.eid, self.seed, stamp, cancel)
                self.report["previous_prefix"] = backup.name
                return True
            finally:
                self.seed = None

    async def investigate(self, diagnosis, symptom, before):
        self.symptom = symptom
        records = self.core._extraction_records(self.eid)
        checked, changes, notes = 0, {}, []
        if records:
            checked, changes, notes = await asyncio.to_thread(
                lab.references, self.entry, records, await self.core.entry_password(self.eid),
                self.core.settings.settings.unrar_tool or None, self.core._trial_cancel, self.scratch,
                self.stage, self.staged)
        self.differences = changes
        report = dict(hashed=checked, differences=list(changes), notes=notes, timeline=self.events)
        self.report = report
        report["symptom"] = symptom
        report["reliability"] = self.reliability
        self.binary = await asyncio.to_thread(lab.digest, Path(self.entry.executable), self.core._trial_cancel)
        hardware = await asyncio.to_thread(repair_state.hardware)
        self.hardware = repair_state.digest(hardware)
        self.environment = await asyncio.to_thread(advanced.environment, self.library, self.entry)
        report["environment"] = self.environment

        def scope(key):
            return crowd.scope(self.binary, (self.entry.release or {}).get("version"), hardware, symptom, key)
        self.scope = scope
        self.recipe = repair_state.digest([self.binary, (self.entry.release or {}).get("version"), symptom])
        self.previous = ""
        recent = self.core.repair_history(self.eid)["recent"]
        for row in reversed(recent):
            if row.get("environment") and row.get("symptom") == symptom:
                report["changes"] = advanced.drift(row["environment"], self.environment)
                break
        for row in reversed(recent):
            if (row.get("hardware") == self.hardware and row.get("symptom") == symptom and row.get("trial_setup")):
                if (row.get("confirmed_setup") and row.get("player") is True and not row.get("rolled_back")):
                    self.previous = row["trial_setup"]
                    report["profile"] = ("same build" if row.get("binary") == self.binary and
                                         row.get("build") == self.build else "changed build, retesting")
                break
        verdict = dict(before=before, applied=self.core._repair_applied, findings=diagnosis["findings"][:5],
                       analysis=report, status="not_fixed", kept=None)
        intermittent = (symptom in {"crash_later", "random_quit"} or self.library.trial_watch or
                        any("crash" in row.get("observed_issues", []) for row in recent[-3:]))
        if intermittent:
            self.confirmations = max(4, self.confirmations)
        base = await self.test("Reproduce in an isolated installation")
        if intermittent or report.get("changes") or report.get("profile", "").startswith("changed"):
            for _ in range(2 if intermittent else 1):
                if not lab.menu(base):
                    break
                base = await self.test("Repeat the current setup to check reliability")
        self.original_error = self.evidence
        self.base_ev = self.last_ev
        pad_choices = []
        if symptom == "controller":
            status = await asyncio.to_thread(self.library.controller_status, self.eid)
            self.steam_pad = bool(status.get("valve") or status.get("profile") == "steam")
            pad_choices = advanced.controller_choices(self.entry, status, base.get("probe") or {})
            report["controller"] = {"missing_layout": not status.get("options"), "virtual": status.get("pads", 0),
                                    "steam_input": self.steam_pad}
        if symptom in probes.PROBED and base.get("probe"):
            answer = await self.core._symptom_answer(self.eid, symptom, base)
            if answer:
                return dict(verdict, **answer)
        if lab.menu(base):
            if self.late:
                await self.candidates(diagnosis, self.library._proton_for(self.entry))
                late = await self.core._fix_late_crash(self.eid, self.late, symptom, self.step, before, lab=self)
                return dict(late, analysis=report)
            if symptom in ("settings", "mods"):
                choices = await self.candidates(diagnosis, self.library._proton_for(self.entry))
                for choice in choices.values():
                    if (choice.get("gen_id") or "").startswith(("clean:", "mods:", "disable:", "toggle:no-")):
                        if self.used >= self.limits.launches:
                            break
                        await self.test(choice["label"], choice["overrides"])
            difference = await asyncio.to_thread(self.core._real_start_difference, self.eid, base)
            if difference and difference.get("fix"):
                await self.verify_source()
                message = await self.core.apply_fix(self.eid, *difference["fix"])
                verdict["applied"].append(message)
                return dict(verdict, status="changed", reason=difference["text"])
            if symptom in ("load_save", "crash_later"):
                return dict(verdict, status="seen", verify_play=True,
                            reason="Startup passed. Reproduce the problem in gameplay for a targeted repair.")
            return dict(verdict, status="changed" if verdict["applied"] else "seen",
                        reason=(difference or {}).get("text") or "The original setup reached the menu.")
        if base["outcome"] not in ("crashed", "symptom", "exited") and not base.get("stuck"):
            return dict(verdict, reason="Could not reproduce a game failure.")
        self.initial, fresh = await self.follow(self.base_ev)
        self.core._pattern = repair_planner.pattern(self.entry, symptom, fresh["findings"])
        if self.core._pattern:
            from ezgd.library import repair_reports
            rows = repair_reports.load(self.core._attempts_path())
            for key in ("generated", "generated_deep"):
                fresh[key] = repair_planner.rank_generated(fresh.get(key, []), rows, self.core._pattern)
        profile = await asyncio.to_thread(advanced.hardware_profile)
        self.initial[:0] = pad_choices + advanced.hardware_options(self.entry, symptom, self.original_error, profile)
        if self.symptom == "load_save":
            report["save_problem"] = "Save files are preserved. Verify loading the affected slot during play."
        diagnosis = dict(diagnosis, findings=fresh["findings"] + diagnosis["findings"],
                         generated=fresh.get("generated", []) + diagnosis.get("generated", []),
                         generated_deep=fresh.get("generated_deep", []) + diagnosis.get("generated_deep", []))
        report.update(await asyncio.to_thread(proton_checks.scan, self.entry, self.library.prefix_dir(self.eid),
                                              self.library._proton_for(self.entry), self.original_error))
        prefix = self.library.prefix_dir(self.eid)
        env, dirs = recovery.windows_options(self.entry, self.original_error, prefix)
        self.initial[:0] = env
        if dirs and prefix.is_dir() and self.library._proton_for(self.entry):
            self.profile_dirs = dirs
            try:
                if lab.menu(await self.test("Missing Windows folders")) and await self.confirm("Verify folders"):
                    await self.verify_source()
                    recovery.directories(prefix, dirs)
                    verdict["applied"].append("Restored Windows profile folders")
                    self.core._expect_followup(self.eid, "Windows profile folders")
                    return dict(verdict, status="fixed", kept="Profile folders", checked="repeated menu checks")
            finally:
                self.profile_dirs = []
        if self.staged:
            self.restoring = True
            try:
                if lab.menu(await self.test("Restore damaged assets in the copy")) and await self.confirm("Verify assets"):
                    await self.verify_source()
                    backup = await asyncio.to_thread(recovery.publish_files, Path(self.entry.install_path),
                                                     changes, self.staged, self.core._trial_cancel)
                    report["asset_backup"] = backup.name
                    verdict["applied"].append("Restored verified game assets")
                    self.core._expect_followup(self.eid, "restored assets", ["repair_files"])
                    return dict(verdict, status="fixed", kept="Restored assets", checked="repeated menu checks")
            finally:
                self.restoring = False
        expected = {f["fix"]["value"] for f in diagnosis["findings"]
                    if (f.get("fix") or {}).get("kind") == "script_patch"}
        if self.plans and symptom in ("", "no_start", "black_screen", "freeze", "loading"):
            backup = await self.script_test(expected or {p.token for p in self.plans}, base if expected else None)
            if backup:
                before["script_backup"] = backup
                verdict["applied"].append("Repaired game scripts")
                self.core._expect_followup(self.eid, "a script repair", ["script_patch"])
                return dict(verdict, status="fixed", kept="Verified script repair", checked="repeated menu checks")
        configs = list(engine_repairs.preferences(self.entry, changes, self.original_error))
        if len(configs) == 1 and symptom in ("", "no_start", "black_screen", "freeze", "loading"):
            backup = await self.config_test(configs[0])
            if backup:
                before["script_backup"] = backup
                verdict["applied"].append("Reconstructed preferences")
                self.core._expect_followup(self.eid, "a preferences repair", ["script_patch"])
                return dict(verdict, status="fixed", kept="Reconstructed preferences", checked="repeated menu checks")
        conflict = await self.isolate(await asyncio.to_thread(lab.plugins, self.entry))
        if conflict:
            report["conflict"] = conflict
            report["conflict_hash"] = await asyncio.to_thread(recovery.mod_signature, self.entry, conflict)
            report["build"] = self.build
            return dict(verdict, reason="The menu returned without these add-ons. Review them before disabling: "
                        + ", ".join(conflict))
        # Changes with a trial representation must be proven in the copy. Reuse the
        # regular automatic repair policy for structural actions without one.
        tested = {"winetricks", "enable_fix", "launch_args", "set_executable", "restore_setup"}
        structural = [f for f in diagnosis["findings"] if (f.get("fix") or {}).get("kind")
                      in self.core.AUTO_FIX_KINDS and f["fix"]["kind"] not in tested]
        if structural and not self.plans:
            previous = len(verdict["applied"])
            await self.core._auto_repair(self.eid, structural, verdict["applied"], self.step, "Repairing")
            if len(verdict["applied"]) > previous:
                self.entry = self.library.get(self.eid)
                self.build = repair_state.build(self.entry)
                self.binary = await asyncio.to_thread(lab.digest, Path(self.entry.executable), self.core._trial_cancel)
                base = await self.test("Verify structural repairs")
                if lab.menu(base) and await self.confirm("Structural repairs"):
                    return dict(verdict, status="fixed", kept="Structural repairs", checked="repeated menu checks")
                self.base_ev, self.original_error = self.last_ev, self.evidence
                self.initial, diagnosis = await self.follow(self.last_ev)
                report.update(await asyncio.to_thread(proton_checks.scan, self.entry, prefix,
                                                      self.library._proton_for(self.entry), self.original_error))
        prefix_issue = any("prefix" in f.get("key", "") for f in diagnosis["findings"])
        rebuilt = False
        if prefix_issue:
            try:
                rebuilt = await self.rebuild()
            except (ValueError, OSError) as exc:
                self.core._check_stop()
                report["notes"].append(f"Prefix reconstruction skipped · {exc}")
        if rebuilt:
            verdict["applied"].append("Rebuilt Proton prefix")
            self.core._expect_followup(self.eid, "replacement prefix", ["repair_prefix"])
            return dict(verdict, status="fixed", kept="Rebuilt prefix", checked="repeated menu checks")
        if self.deferred and not verdict["applied"]:
            # A script fix can expose an unrelated graphics or runtime failure.
            self.patches = self.deferred
            self.evidence = self.deferred_ev.get("extra", "") + "\n" + (self.deferred_ev.get("text") or "")
            extra, secondary = await self.follow(self.deferred_ev)
            self.initial[:0] = extra
            diagnosis["findings"] += secondary["findings"]
        winner, report["regressions"] = await self.settings(diagnosis, base)
        if not winner:
            if verdict["applied"]:
                return dict(verdict, status="changed", reason="Repairs were applied but startup is still unconfirmed.")
            return dict(verdict, reason="No confirmed repair in the tested setups.")
        self.guard()
        await asyncio.to_thread(self.check_tool, winner["overrides"], self.core._trial_cancel)
        await self.verify_source()
        if not self.supported(winner["overrides"]):
            raise SourceError("The tested paths or settings changed. Run the check again.")
        self.core._trial_setup = repair_state.digest(winner["overrides"])
        if not self.patches:
            verdict["recipe"] = self.recipe
        if (not self.patches and self.core.settings.settings.share_knowledge
                and self.core.settings.settings.share_super_deep_outcomes):
            verdict["scope"] = self.scope(self.core._trial_setup)
        script = None
        if self.patches:
            if "executable" in winner["overrides"]:
                return dict(verdict, reason="Retest the script change with the new executable selected.")
            script = await self.commit_patches()
        try:
            message = await self.core.apply_trial(self.eid, winner["overrides"], winner.get("gen_id"))
        except BaseException:
            if script:
                script_repair.restore(script_repair.backup_dir(self.core.paths.data, self.eid) / script, self.entry)
            raise
        if script:
            before["script_backup"] = script
            verdict["applied"].append("Repaired game scripts")
        verdict["applied"].append(message)
        if self.first_trace and not self.patches:
            try:
                self.core._remember(self.first_trace, diagnose.engine_of(Path(self.entry.executable)), self.entry.title,
                                    [], winner["overrides"], [winner["label"]])
            except OSError:
                report["notes"].append("Could not update local crash memory.")
        return dict(verdict, status="fixed" if symptom in ("", "no_start", "black_screen", "loading") else "trying",
                    kept=winner["label"], checked="repeated menu checks")
