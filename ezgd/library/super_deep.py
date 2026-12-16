"""Bounded, local Super Deep investigation. Only called behind the release gate."""
from __future__ import annotations

import asyncio
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from ezgd.library import crowd, engine_repairs, proton_checks, repair_state, repairs, script_repair, trial_lab as lab
from ezgd.sources.base import SourceError


def safe_args(args):
    return (isinstance(args, str) and len(args) <= 2048
            and bool(re.fullmatch(r"[\w .,:=+%-]*", args))
            and args.count("%command%") <= 1
            and not re.search(r"(?i)(?:LD_|WINEPREFIX|PATH=|STEAM_COMPAT_|PRELOAD|DLLPATH|__GL_)", args)
            and all(re.fullmatch(r"(?:PROTON|DXVK|VKD3D|RENPY)_[A-Z_0-9]+=[\w.,:+-]+", part)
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
            run = self.library.run_trial(eid, cand, n, cancel, trial_entry=trial, **kw)
            lab.check_cancel(cancel)
            ev = self.library.trial_evidence.get(eid, {}).get(n, {})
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
        if overrides and result.get("outcome") == "error":
            return result
        if (not result.get("comparable", True) or result.get("rejected")
                or not self.library.trial_evidence.get(self.eid, {}).get(n)):
            raise SourceError("The test could not reproduce the original environment.")
        sample = self.reliability.setdefault(repair_state.digest(
            [overrides, self.disabled, [p.token for p in self.patches]]), {"passes": 0, "tests": 0})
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

    async def candidates(self, diagnosis, current):
        generated = diagnosis.get("generated", []) + diagnosis.get("generated_deep", [])
        choices = self.library.trial_candidates(self.eid, diagnosis["findings"], generated, deep=True)
        tools = set()
        if self.entry.launch_method in ("auto", "proton") and self.entry.executable.lower().endswith(".exe"):
            for tool in self.library.protons():
                if tool != current and await asyncio.to_thread(proton_checks.allowed, self.library, tool,
                                                              self.pins, self.core._trial_cancel):
                    tools.add(tool.name)
                    choices.append(dict(label=f"Test {tool.name}", overrides={"proton_version": tool.name}))
        if renderer := engine_repairs.renderer(self.entry, self.original_error):
            choices.insert(0, renderer)
        runtime = proton_checks.runtimes(self.report)
        if runtime and shutil.which("winetricks"):
            choices.insert(0, runtime)
        result = {}
        for choice in choices:
            ov = choice["overrides"]
            if not ov or set(ov) - {"launch_args", "compat", "proton_version", "winetricks"}:
                continue
            if "proton_version" in ov and ov["proton_version"] not in tools:
                continue
            if "winetricks" in ov and (not runtime or ov != runtime["overrides"] or not shutil.which("winetricks")):
                continue
            if "launch_args" in ov and not safe_args(ov["launch_args"]):
                continue
            if repairs.changes_setup(self.entry, ov):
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
        if self.previous in choices:
            candidates.insert(0, candidates.pop(candidates.index(choices[self.previous])))
        failed = []
        winner = None
        for candidate in candidates[:10]:
            ov = candidate["overrides"]
            run = await self.test(candidate["label"], ov)
            version = ov.get("proton_version") if len(ov) == 1 else None
            if version and not lab.menu(run):
                versions.append((version, run))
            if lab.menu(run):
                reduced = await self.reduce_setup(ov)
                if await self.confirm(candidate["label"], reduced):
                    if version:
                        versions.append((version, run))
                        await self.narrow_regression(versions, choices)
                    winner = candidate if reduced == ov else dict(label="Reduced setup", overrides=reduced)
                    break
            failed.append(run)
        if not winner:
            for combined in self.library.combine_candidates(failed)[:3]:
                ov = combined["overrides"]
                if not lab.menu(await self.test(combined["label"], ov)):
                    continue
                ov = await self.reduce_setup(ov)
                if await self.confirm("Confirm reduced setup", ov):
                    winner = dict(label="Tested combination", overrides=ov)
                    break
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
            return await self.investigate(diagnosis, symptom, before)
        except (ValueError, InterruptedError) as exc:
            self.core._check_stop()
            raise SourceError(str(exc)) from exc
        finally:
            self.library.script_trial = None

    async def investigate(self, diagnosis, symptom, before):
        records = self.core._extraction_records(self.eid)
        checked, changes, notes = 0, {}, []
        if records:
            checked, changes, notes = await asyncio.to_thread(
                lab.references, self.entry, records, await self.core.entry_password(self.eid),
                self.core.settings.settings.unrar_tool or None, self.core._trial_cancel, self.scratch)
        report = dict(hashed=checked, differences=list(changes), notes=notes, timeline=self.events)
        self.report = report
        report["reliability"] = self.reliability
        self.binary = await asyncio.to_thread(lab.digest, Path(self.entry.executable), self.core._trial_cancel)
        hardware = await asyncio.to_thread(repair_state.hardware)
        self.hardware = repair_state.digest(hardware)

        def scope(key):
            return crowd.scope(self.binary, (self.entry.release or {}).get("version"), hardware, symptom, key)
        self.scope = scope
        self.previous = ""
        recent = self.core.repair_history(self.eid)["recent"]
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
        if intermittent or report.get("profile", "").startswith("changed"):
            for _ in range(2 if intermittent else 1):
                if not lab.menu(base):
                    break
                base = await self.test("Repeat the current setup to check reliability")
        self.original_error = self.evidence
        if lab.menu(base):
            return dict(verdict, status="seen", reason="The original setup reached the menu.")
        if base["outcome"] not in ("crashed", "symptom", "exited"):
            return dict(verdict, reason="Could not reproduce a game failure.")
        report.update(await asyncio.to_thread(proton_checks.scan, self.entry, self.library.prefix_dir(self.eid),
                                              self.library._proton_for(self.entry), self.original_error))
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
            return dict(verdict, reason="The menu returned without these add-ons. Review them before disabling: "
                        + ", ".join(conflict))
        winner, report["regressions"] = await self.settings(diagnosis, base)
        if not winner:
            return dict(verdict, reason="No confirmed repair in the tested setups.")
        self.guard()
        await asyncio.to_thread(self.check_tool, winner["overrides"], self.core._trial_cancel)
        await self.verify_source()
        self.core._trial_setup = repair_state.digest(winner["overrides"])
        verdict.update(binary=self.binary, hardware=self.hardware)
        if self.core.settings.settings.share_knowledge and self.core.settings.settings.share_super_deep_outcomes:
            verdict["scope"] = self.scope(self.core._trial_setup)
        message = await self.core.apply_trial(self.eid, winner["overrides"], winner.get("gen_id"))
        verdict["applied"].append(message)
        return dict(verdict, status="fixed" if symptom in ("", "no_start", "black_screen", "loading") else "trying",
                    kept=winner["label"], checked="repeated menu checks")
