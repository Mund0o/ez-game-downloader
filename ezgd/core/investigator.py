"""The investigator: reads one detailed run, asks why it ended, tests the one change the evidence points at in a
throw-away copy, and follows the next error — like a person debugging it.

Suspects come from failures solved before, the last run that worked, the run's own trace, other versions of the graphics
layers, and the regular checks. For a crash while playing, which no test start can show, one idea at a time is set on
trial and the next sessions decide. Tests and changes themselves are ``fixing``'s."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

from ezgd.core.fixing import RepairStopped
from ezgd.core.fsutil import safe_dirname
from ezgd.core.fsutil import save_json as _save_json
from ezgd.core.part import CorePart
from ezgd.library import repairs

log = logging.getLogger(__name__)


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


class Investigator(CorePart):
    # ------------------------------------------------------------ following the error (the investigator)
    FOLLOW_STEPS = 6                    # errors followed one after another
    FOLLOW_TESTS = 3                    # suspects tested for one error before the trail is called cold
    # what a test may change: a suspect from the regular checks is tested only for these (file repairs are made
    # for real by _auto_repair; .NET is installed for real — far too slow for a test copy)
    FOLLOW_FINDING_KINDS = ("enable_fix", "add_args", "launch_args", "winetricks", "set_overrides", "proton")
    FOLLOW_FINDING_CONFIDENCE = 0.6

    def _trace(self, ev: dict, exe: Path):
        from ezgd.library import tracer
        return tracer.trace(ev.get("text") or "", exe, exit_code=ev.get("exit_code"), seconds=ev.get("seconds"),
                            ran=ev.get("exit_code") is None, extra=ev.get("extra") or "")

    def _trace_suspects(self, cur, e, engine, good):
        """All repair modes use the last working run, trace analysis and local crash memory."""
        from ezgd.library import tracer
        chain, suspects = tracer.follow(cur, e, good)
        if good:
            diff, more = tracer.compare(good, cur)
            chain += diff
            suspects = more + suspects
            if good.get("proton_build") and cur.setup.get("proton_build") and \
                    good["proton_build"] != cur.setup["proton_build"]:
                p = self._proton_with_build(good["proton_build"])
                if p is not None:
                    suspects.append(tracer.Suspect(f"proton-build:{p.name}", f"Use {p.name}",
                                                   f"It worked with {good['proton_build']}, which is {p.name}.",
                                                   0.8, overrides={"proton_version": p.name}))
        suspects = self._recall(cur, engine, e) + suspects
        return chain, suspects

    def _finding_suspects(self, entry_id: int, d: dict, trace) -> list:
        """What the regular checks found in the same run, as suspects to test (after the traced ones)."""
        from ezgd.library import tracer
        out = []
        wine_evidence = bool(trace.unimplemented) or any(f["key"].startswith(("proton-lacks", "unimplemented"))
                                                         for f in d["findings"])
        for f in d["findings"]:
            fx = f.get("fix") or {}
            if f["confidence"] < self.FOLLOW_FINDING_CONFIDENCE or fx.get("kind") not in self.FOLLOW_FINDING_KINDS:
                continue
            if fx["kind"] == "proton" and not wine_evidence:
                continue                                 # another Proton only when the evidence is about Wine
            if fx["kind"] == "winetricks" and any(v.startswith("dotnet") for v in fx["value"].split()):
                continue
            cands = self.library.trial_candidates(entry_id, [f], [], protons=False)[1:]
            if not cands:
                continue
            out.append(tracer.Suspect(f"finding:{f['key']}", fx.get("label") if fx.get("label") not in (None, "Apply")
                                      else f["title"], f["title"], f["confidence"], overrides=cands[0]["overrides"]))
        return out

    PATIENT_SECONDS = 120               # a test still starting up at 45 s (shaders, first-start setup) gets this once

    def _memory_path(self) -> Path:
        return self.library.paths.data / "crash_memory.json"

    def _remember(self, first, engine, title: str, fixes: list[dict], overrides: dict, labels: list[str]) -> None:
        """A solved failure into the crash memory (and shared). A switch of Proton is also kept as "a Proton of
        that kind", which other games and other computers can use — the exact name only fits this game here, and
        GE-Proton was the most common fix of all while nothing about it could be reused."""
        from ezgd.library import tracer
        p = next((x for x in self.library.protons() if x.name == overrides.get("proton_version")), None)
        fx = tracer.proton_fix(p) if p is not None else None
        if fx is not None and not any(f.get("proton_kind") for f in fixes):
            fixes = [*fixes, fx]
        attempt = getattr(self.core.fixing, "_attempt", None)
        tracer.remember(self._memory_path(), first, engine, title, fixes, overrides, labels, attempt=attempt)
        if not attempt:
            self.core.sharing.publish_soon()

    def _recall(self, cur, engine, e) -> list:
        """Failures solved before that look like ``cur`` (this computer's memory and everyone's)."""
        from ezgd.library import tracer
        return tracer.recall(self._memory_path(), cur, engine, e.title, self.core.sharing.records(),
                             protons=self.library.protons(), current=self.library._proton_for(e))

    def _good_run_path(self, entry_id: int) -> Path:
        d = self.library.paths.data / "investigations"
        d.mkdir(parents=True, exist_ok=True)
        return d / f"good-{entry_id}.json"

    def _load_good_run(self, entry_id: int) -> dict | None:
        try:
            return json.loads(self._good_run_path(entry_id).read_text("utf-8"))
        except (OSError, ValueError):
            return None

    def _save_good_run(self, entry_id: int, trace) -> None:
        from ezgd.library import tracer
        try:
            _save_json(self._good_run_path(entry_id), tracer.summary(trace))
        except OSError:
            pass

    def _proton_with_build(self, build: str):
        """An installed Proton whose build is ``build`` (the one that worked, still installed under another name —
        "Proton-GE Latest" updated in place to GE-Proton11-7 broke OnlineFix games while 11-5 sat next to it)."""
        for p in self.library.protons():
            try:
                if (Path(p.path) / "version").read_text("utf-8", "replace").strip()[:80] == build:
                    return p
            except OSError:
                continue
        return None

    def _write_report(self, entry_id: int, lines: list[str]) -> str | None:
        """The investigation, step by step, as a text file in the app's reports folder (readable later without
        anyone to explain it)."""
        try:
            e = self.library.get(entry_id)
            folder = self.library.paths.data / "reports"
            folder.mkdir(parents=True, exist_ok=True)
            p = folder / f"investigation-{safe_dirname(e.title)}-{time.strftime('%Y%m%d-%H%M%S')}.txt"
            p.write_text(f"Fix my game — {e.title}\n{time.strftime('%Y-%m-%d %H:%M')}\n\n" + "\n".join(lines) + "\n",
                         "utf-8")
            return str(p)
        except OSError:
            return None

    async def _follow_errors(self, entry_id: int, symptom: str, ev: dict | None, step, results: list[dict],
                             applied: list[str]) -> dict:
        """Read one detailed run, ask why it ended, test the one change the evidence points at in a throw-away copy,
        read that run, and follow the next error — like a person debugging it. A change is kept when its prediction
        came true or the game got further; nothing is changed for real here.

        Evidence, strongest first: failures solved before that look the same (crash memory), what differs from the
        last run that worked, the run's own trace (error message, crash, replaced DLLs, missing files and registry
        keys), the regular checks. When the trail goes cold, one closer look (registry lookups recorded) before
        giving up. A fix that works is trimmed to the parts it really needs.

        Returns {"kept", "labels", "notes", "how": fixed|partial|cold|ran, "d", "report", "first"}."""
        from ezgd.library import tracer
        from ezgd.library.diagnose import engine_of
        from ezgd.library.manager import merge_overrides
        e = self.library.get(entry_id)
        exe = Path(e.executable)
        engine = engine_of(exe)
        memory = self._memory_path()
        good = self._load_good_run(entry_id)
        parts: list[tuple[str, dict, object]] = []      # (label, its own change, the suspect) — for trimming
        kept: dict = {}
        notes: list[str] = []
        report: list[str] = []
        tried: set[str] = set()
        no_change: list[str] = []
        d: dict = {"findings": []}
        res = {"kept": kept, "labels": [], "notes": notes, "how": "cold", "d": d, "report": None, "first": None}

        def say(name: str, text: str, status: str = "running") -> None:
            step(name, status, text)
            report.append(f"[{name}] {text}")

        if self.core.fixing._watch_note():
            report.append(f"[Watching longer] {self.core.fixing._watch_note()}")

        async def trial(label: str, overrides: dict, **kw) -> tuple[dict, dict | None]:
            cand = {"label": label, "overrides": overrides}
            kw = {k: v for k, v in kw.items() if v}       # (only what differs from a normal test)
            r = await self.core.fixing._test_setup(entry_id, cand, len(results) + 1,
                                        self.core.fixing._trial_cancel, **kw)
            r["overrides"] = overrides
            results.append(r)
            return r, self.library.trial_evidence.get(entry_id, {}).get(len(results))

        def finish(how: str) -> dict:
            res.update(kept=kept, labels=[p[0] for p in parts], how=how, d=d)
            report.append(f"\nResult: {how}" + (" — kept: " + "; ".join(res["labels"]) if res["labels"] else ""))
            res["report"] = self._write_report(entry_id, report)
            if res["first"] is not None and no_change:
                tracer.remember_no_help(memory, res["first"], engine, e.title, no_change)
            return res

        if ev is None:                                   # one start with Wine's detailed logging: the evidence
            say("Following the error 1", "starting the game once with detailed logging")
            r, ev = await trial("Current setup", {})
            if repairs.passed(r):
                say("Following the error 1", "it ran with its current setup", "done")
                if ev:
                    self._save_good_run(entry_id, self._trace(ev, exe))
                return finish("ran")
            if ev is None:
                return finish("cold")
        cur = self._trace(ev, exe)
        res["first"] = cur
        tried |= tracer.no_help(memory, cur, engine, e.title)
        looked_closer = cur.keys_traced
        n = 0
        while n < self.FOLLOW_STEPS and not self.core.fixing._trial_cancel.is_set():
            n += 1
            name = f"Following the error {n}"
            chain, suspects = self._trace_suspects(cur, e, engine, good)
            suspects += await self._layer_suspects(entry_id, cur)
            d = await self.core.fixing.diagnose_game(entry_id, symptom, evidence=ev)      # the regular checks, same run
            suspects += self._finding_suspects(entry_id, d, cur)
            best: dict[str, object] = {}
            for s_ in suspects:                          # one per key, the most confident wins
                if s_.key not in best or s_.confidence > best[s_.key].confidence:
                    best[s_.key] = s_
            suspects = sorted(best.values(), key=lambda x: -x.confidence)
            notes.append(" ".join(chain))
            say(name, " ".join(chain[:6]))
            # .NET named by the evidence: installed for real (a test copy would take far too long), then followed
            dotnet = next((x for x in suspects if x.key not in tried and x.fix is not None and x.confidence >= 0.85
                           and any(v.startswith("dotnet") for v in getattr(x.fix, "winetricks", []))), None)
            if dotnet is not None:
                tried.add(dotnet.key)
                verbs = list(dotnet.fix.winetricks)
                say(name, f"installing {' '.join(verbs)} (the evidence names it; a few minutes)")
                try:
                    msg = await self.core.fixing.apply_fix(entry_id, "winetricks", " ".join(verbs))
                except RepairStopped:
                    raise
                except Exception as exc:
                    self.core.fixing._repair_failures.append(f"{dotnet.title} — {exc}")
                    say(name, f"✗ {dotnet.title} — {exc}")
                else:
                    applied.append(f"{dotnet.title} — {msg}")
                    r, nev = await trial(dotnet.title, kept)
                    if repairs.passed(r):
                        return finish("fixed" if kept else "ran")
                    if nev:
                        cur, ev = self._trace(nev, exe), nev
                        continue
            moved = False
            tested = 0
            for sx in suspects:
                if self.core.fixing._trial_cancel.is_set() or tested >= self.FOLLOW_TESTS:
                    break
                if sx.key in tried or sx.confidence < 0.3:
                    continue
                tried.add(sx.key)
                ov = sx.changes(e)
                if not ov or any(v.startswith("dotnet") for v in ov.get("winetricks") or []):
                    continue
                merged = merge_overrides(kept, ov) if kept else ov
                if not merged or merged == kept or not repairs.changes_setup(e, merged):
                    continue
                tested += 1
                say(name, f"testing: {sx.title} — {sx.why}")
                r, nev = await trial(sx.title, merged, deep="no_key" in sx.expect)
                r["why"] = sx.why
                if (r["outcome"] == "ran" and r.get("stuck") and not self.core.fixing._trial_cancel.is_set()
                        and self.core.fixing._key(merged) not in self.core.fixing._slow_setups and r.get("picture") not in ("frozen", "error")
                        and (r.get("seconds") or 0) < self.PATIENT_SECONDS):
                    say(name, f"{sx.title}: still starting after {r.get('seconds')}s — giving it "
                              f"{self.PATIENT_SECONDS}s")
                    r, nev = await trial(sx.title + " (longer)", merged, seconds=self.PATIENT_SECONDS)
                if nev is None:
                    say(name, f"✗ {sx.title}: {r['detail']}")
                    no_change.append(sx.key)
                    continue
                after = self._trace(nev, exe)
                v, why = tracer.verdict(cur, after, sx.expect)
                if repairs.passed(r):
                    v, why = "fixed", r["detail"]
                elif v == "fixed":
                    v, why = "no-change", r["detail"]      # it runs, but the reported problem is still there
                ok = v in ("fixed", "progress", "confirmed")
                say(name, f"{'✓' if ok else '✗'} {sx.title}: {why}")
                if not ok:
                    no_change.append(sx.key)
                    continue
                kept, cur, ev, moved = merged, after, nev, True
                parts.append((sx.title, ov, sx))
                if v == "fixed" and repairs.passed(r):
                    kept = await self._trim(entry_id, parts, kept, trial, say, name)
                    res["good"] = after
                    fixes = [x.fix.to_dict() for _l, _o, x in parts if x.fix is not None]
                    res["memory"] = (res["first"], engine, e.title, fixes, kept, [p[0] for p in parts])
                    say(name, f"✓ fixed by: {'; '.join(p[0] for p in parts)}", "done")
                    return finish("fixed")
                break
            if moved:
                say(name, f"✓ kept: {parts[-1][0]} — following the next error", "done")
                continue
            if not looked_closer and not self.core.fixing._trial_cancel.is_set():
                # the trail is cold with what this run recorded: one closer look — the registry too
                looked_closer = True
                say(name, "no lead in this run — looking closer (recording every file and registry lookup)")
                r, nev = await trial("Looking closer", kept, deep=True)
                if nev is not None:
                    deeper = self._trace(nev, exe)
                    if repairs.passed(r):
                        res["good"] = deeper
                        say(name, "it ran during the closer look", "done")
                        return finish("fixed" if kept else "ran")
                    cur, ev = deeper, nev
                    n -= 1                               # (the same error, now with more evidence)
                    say(name, "recorded: " + (cur.first_problem()), "done")
                    continue
            say(name, "the trail ends here: " + cur.first_problem(), "done")
            break
        return finish("partial" if kept else "cold")

    async def _symptom_answer(self, entry_id: int, symptom: str, r: dict) -> dict | None:
        """After the first watched test run: an answer that needs no game fix — the problem did not show, it could
        not be checked, or it is the sound setup rather than the game. None: test fixes as usual."""
        seen = r.get("probe") or {}
        cause = seen.get("cause", "")
        if repairs.passed(r):                       # the watched problem did not show in a test run
            if symptom == "slow":
                measured = await asyncio.to_thread(self.library.measure_next_session, entry_id)
                return {"status": "seen", "kept": None, "trials": [r],
                        "reason": f"In a test run it ran smoothly ({r['detail'].split(' — ')[-1]}) — but a test only "
                                  "sees the menu. " + ("Your next session is measured (frame times, no overlay): "
                                                       "play a while, then open Diagnose to see where the time goes."
                                                       if measured else "Install MangoHud to measure a real session.")}
            what = {"no_sound": "If you still hear nothing in the game, check its own audio options (output device, "
                                "volume).",
                    "controller": "If it still does not react in the game: some games only take input while their "
                                  "window is in front, or want an Xbox layout (Steam Input)."}.get(symptom, "")
            return {"status": "seen", "kept": None, "trials": [r],
                    "reason": f"In a test run {seen.get('detail') or 'the problem did not show'}. {what}".strip()}
        if r["outcome"] != "symptom":
            return None                            # it crashed / did not start: that is followed first
        if seen.get("ok") is None and seen:
            return {"status": "seen", "kept": None, "trials": [r], "reason": seen.get("detail", "")}
        if cause == "firewall":
            return {"status": "seen", "kept": None, "trials": [r],
                    "reason": f"{seen['detail'][0].upper()}{seen['detail'][1:]}. That is this computer's firewall, not "
                              "the game. To let the game through, allow its port (needs administrator rights): "
                              f"{seen.get('command', '')}. Many games pick a new port each time — Steam's relay, on by "
                              "default, does not need one."}
        if cause == "steam-off":
            return {"status": "seen", "kept": None, "trials": [r],
                    "reason": "OnlineFix plays online through Steam, and Steam was not running. Start Steam and sign "
                              "in (any account), then start the game."}
        if cause in ("muted-output", "muted-stream", "other-output"):
            return {"status": "seen", "kept": None, "trials": [r],
                    "reason": f"{seen['detail'][0].upper()}{seen['detail'][1:]} — that is your sound setup, not the "
                              "game, so no game setting would change it. Change it in the volume mixer (your system's "
                              "sound settings, or pavucontrol)."}
        if symptom == "slow" and "could not be measured" in r.get("detail", ""):
            return {"status": "seen", "kept": None, "trials": [r], "reason": r["detail"].removeprefix("kept running, ")
                    .capitalize()}
        return None

    async def _trim(self, entry_id: int, parts: list, kept: dict, trial, say, name: str) -> dict:
        """A fix of several changes: each is left out once — if the game still runs without it, it was not needed
        (fewer leftovers on the game, nothing that breaks later for no reason)."""
        from ezgd.library.manager import merge_overrides
        if len(parts) < 2:
            return kept
        needed = list(parts)
        for part in list(parts):
            if self.core.fixing._trial_cancel.is_set() or len(needed) < 2:
                break
            rest = [p for p in needed if p is not part]
            merged: dict | None = {}
            for _l, ov, _s in rest:
                merged = merge_overrides(merged, ov) if merged else ov
                if merged is None:
                    break
            if not merged:
                continue
            say(name, f"is “{part[0]}” really needed? testing without it")
            r, _ev = await trial(f"Without: {part[0]}", merged)
            if repairs.passed(r):
                needed = rest
                kept = merged
                say(name, f"✓ not needed: {part[0]} — left out")
            else:
                say(name, f"✓ needed: {part[0]}")
        parts[:] = needed
        return kept

    LATE_TESTS = 4                      # ideas checked with a hidden start (must still start fine) per round

    async def _late_suspects(self, entry_id: int, rec: dict, symptom: str, cur, ev: dict) -> tuple[list[str], list]:
        """The reasoning about a crash / freeze while playing, and what to try, most likely first."""
        from ezgd.library import tracer
        from ezgd.library.diagnose import engine_of
        e = self.library.get(entry_id)
        engine = engine_of(Path(e.executable))
        good = self._load_good_run(entry_id)
        chain, suspects = tracer.follow(cur, e, good)
        if rec.get("kind") == "freeze":
            snap = rec.get("freeze") or {}
            chain.insert(0, f"It froze after {max(1, (rec.get('played') or 0) // 60)} min. {snap.get('verdict', '')}")
            kinds = {t.get("kind") for t in snap.get("threads") or []}
            if kinds & {"gpu", "busy", "waiting"}:
                cur_proton = (self.library._proton_for(e).name if self.library._proton_for(e) else "")
                for p in self.library.protons():
                    if p.name != cur_proton:
                        suspects.append(tracer.Suspect(f"proton:{p.name}", f"Use {p.name}",
                                                       "A hang in Wine or the graphics layer: another Proton build "
                                                       "brings other versions of both.",
                                                       0.5 if "ge" in p.name.lower() else 0.4,
                                                       overrides={"proton_version": p.name}))
        suspects = self._recall(cur, engine, e) + suspects
        suspects += await self._layer_suspects(entry_id, cur)
        d = await self.core.fixing.diagnose_game(entry_id, symptom or "crash_later", evidence=ev)
        suspects += self._finding_suspects(entry_id, d, cur)
        for g in (d.get("generated") or [])[:6]:                 # the fix generator's ideas for "crashes after a while"
            suspects.append(tracer.Suspect(f"gen:{g['gen_id']}", g["label"], g.get("why", ""), 0.45,
                                           overrides=g["overrides"]))
        no = tracer.no_help(self._memory_path(), cur, engine, e.title)
        best: dict = {}
        for x in suspects:                    # one per actual change (the trace and the checks name some alike)
            if x.key in no:
                continue
            k = _change_key(x.changes(e), e.executable)
            if k not in best or x.confidence > best[k].confidence:
                best[k] = x
        return chain, sorted(best.values(), key=lambda x: -x.confidence)

    async def _fix_late_crash(self, entry_id: int, rec: dict, symptom: str, step, before: dict, lab=None) -> dict:
        """A crash (or freeze) minutes into playing: start from the real one. Each idea is checked with a hidden
        start (the game must still start as well as before); the first that does is applied for real, on trial —
        the next play session decides: past the old crash time → kept; the same crash → undone, the next idea."""
        from ezgd.library import crashes, tracer
        e = self.library.get(entry_id)
        report: list[str] = []
        verdict: dict = {"applied": [], "before": before, "findings": [], "investigation": []}

        def say(name: str, text: str, status: str = "running") -> None:
            step(name, status, text)
            report.append(f"[{name}] {text}")
        ev = crashes.evidence(rec)
        if ev is None:
            verdict.update(status="not_fixed", kept=None, reason="The crash record could not be read.")
            return verdict
        cur = self._trace(ev, Path(e.executable))
        chain, suspects = await self._late_suspects(entry_id, rec, symptom, cur, ev)
        verdict["investigation"] = [" ".join(chain)]
        say("Following the crash", crashes.summary(rec) + ". " + " ".join(chain[1:5]))
        if not suspects:
            verdict.update(status="not_fixed", kept=None, reason="Nothing in the crash points to a change to try. "
                           + " ".join(chain[:4]), report=self._write_report(entry_id, report))
            say("Following the crash", "no idea to try", "done")
            return verdict
        say("Checking", "how far it gets with its current setup (hidden start)")
        if lab is None:
            await self.core.fixing._test_setup(entry_id, {"label": "Current setup", "overrides": {}},
                                   1, self.core.fixing._trial_cancel)
        if lab:
            options = [dict(label=sx.title, overrides=sx.changes(e), suspect=sx) for sx in suspects]
            await lab.review_retries(options)
            suspects = [option["suspect"] for option in options]
        ok: list = []
        n = 1
        for sx in suspects:
            if len(ok) >= 1 or n > self.LATE_TESTS or self.core.fixing._trial_cancel.is_set():
                break
            ov = sx.changes(e)
            if not ov or any(v.startswith("dotnet") for v in ov.get("winetricks") or []):
                continue
            if lab and lab.defer_retry(ov):
                continue
            n += 1
            say("Checking", f"{sx.title} — {sx.why} (does it still start?)")
            if lab:
                if not lab.supported(ov):
                    continue
                r = await lab.test(sx.title, ov)
                fine = lab.accept(r) and await lab.confirm(sx.title, ov)
            else:
                r = await self.core.fixing._test_setup(entry_id, {"label": sx.title, "overrides": ov}, n,
                                           self.core.fixing._trial_cancel)
                fine = repairs.passed(r)
            say("Checking", f"{'✓' if fine else '✗'} {sx.title}: {r['detail']}")
            if fine:
                ok.append((sx, ov))
        if not ok:
            verdict.update(status="not_fixed", kept=None, reason="None of the ideas kept the game starting as before: "
                           + "; ".join(x.title for x in suspects[:4]) + ".", report=self._write_report(entry_id, report))
            say("Checking", "nothing safe to try", "done")
            return verdict
        sx, ov = ok[0]
        problems = [f"crash:{tracer._sig_id(rec.get('fingerprint') or {})}"]
        if lab:
            await lab.verify_source()
        msg = await self.core.fixing.apply_trial(entry_id, ov, sx.gen_id, problems)
        queue = [{"key": x.key, "title": x.title, "overrides": x.changes(e), "gen_id": x.gen_id,
                  "fix": x.fix.to_dict() if x.fix is not None else None}
                 for x in suspects if x is not sx and x.changes(e)
                 and _change_key(x.changes(e), e.executable) != _change_key(ov, e.executable)][:6]
        if lab:
            queue = []  # every subsequent change must pass another isolated test
        fol = self.core.play._followups()
        fol[str(entry_id)] = {"what": [sx.title], "keys": [f"trial:{sx.key}"], "at": time.time(),
                              "attempt": self.core.fixing._attempt, "symptom": "crash_later",
                              "crash_after": rec.get("played") or 0, "kind": rec.get("kind"),
                              "sig": tracer._sig_id(rec.get("fingerprint") or {}), "before": before,
                              "current": {"key": sx.key, "title": sx.title, "overrides": ov, "gen_id": sx.gen_id,
                                          "fix": sx.fix.to_dict() if sx.fix is not None else None},
                              "queue": queue, "record": rec.get("folder")}
        try:
            _save_json(self.core.play._followup_path(), fol)
        except OSError:
            pass
        mins = max(1, (rec.get("played") or 0) // 60)
        say("Trying", f"{sx.title} is set for your next session ({msg}) — "
                      f"if it gets well past {mins} min, it is kept", "done")
        verdict.update(status="trying", kept=sx.title, applied=[f"{sx.title} — on trial"],
                       reason=f"It crashed {mins} min into playing — a test start cannot show that. “{sx.title}” is "
                              f"set now. Play it: if it gets well past {mins} min, it is kept; if it crashes the same "
                              f"way, it is undone and the next idea ({queue[0]['title'] if queue else 'none left'}) "
                              "is set instead.", report=self._write_report(entry_id, report))
        return verdict

    async def _judge_trial_fix(self, entry_id: int, e, rec: dict | None, played: int, p: dict) -> None:
        """The play session after a fix for a crash while playing: kept, undone (and the next one set), or not
        judged yet (quit before the old crash time)."""
        from ezgd.library import crashes, tracer
        from ezgd.library.diagnose import engine_of
        fol = self.core.play._followups()
        after = int(p.get("crash_after") or 0)
        cur = p.get("current") or {}
        engine = engine_of(Path(e.executable)) if e.executable else None
        first = None
        if p.get("record"):
            ev = crashes.evidence({"folder": p["record"]})
            first = self._trace(ev, Path(e.executable)) if ev else None
        if rec is None and played >= max(after * 1.5, after + 600):
            fol.pop(str(entry_id), None)
            self.core.play._write_followups(fol)
            self.core.fixing._update_attempt(p.get("attempt"), "automatic", True)
            self.core.play._record_outcome(e.title, True, [cur.get("title", "the fix")], [f"trial:{cur.get('key')}"], e)
            if first is not None:
                self._remember(first, engine, e.title, [cur["fix"]] if cur.get("fix") else [],
                               cur.get("overrides") or {}, [cur.get("title", "")])
            self.emit("notify", ("The fix held", f"{e.title} ran {played // 60} min without crashing (it used to "
                                 f"crash after {max(1, after // 60)} min) — “{cur.get('title')}” is kept."))
            return
        if rec is None:                                       # quit before the old crash time: not judged yet
            fol[str(entry_id)] = p
            self.core.play._write_followups(fol)
            return
        # it crashed again: this change did not help — undone, the next idea set
        await self.core.fixing.undo_fix_my_game(entry_id, p.get("before") or {})
        self.core.fixing._update_attempt(p.get("attempt"), "automatic", False)
        self.core.play._record_outcome(e.title, False, [cur.get("title", "the fix")], [f"trial:{cur.get('key')}"], e)
        if first is not None and cur.get("key"):
            tracer.remember_no_help(self._memory_path(), first, engine, e.title, [cur["key"]])
        queue = list(p.get("queue") or [])
        nxt = queue.pop(0) if queue else None
        if nxt is None:
            fol.pop(str(entry_id), None)
            self.core.play._write_followups(fol)
            self.emit("notify", ("Still crashing", f"{e.title} crashed again after {max(1, played // 60)} min with "
                                 f"“{cur.get('title')}” — undone. No idea is left; Diagnose has the details."))
            return
        try:
            await self.core.fixing.apply_trial(entry_id, nxt["overrides"], nxt.get("gen_id"))
        except Exception as exc:
            log.warning("could not set the next idea for %s: %s", e.title, exc)
            self.emit("notify", ("Repair stopped", "The next setup could not be applied. Open Diagnose for details."))
            return
        # The next setup is a different change. Reuse the original rollback target, but guard the new settings.
        p["before"]["after"] = repairs.launch_settings(self.library.get(entry_id))
        p.update(current=nxt, queue=queue, crash_after=rec.get("played") or after, at=time.time(),
                 what=[nxt["title"]], keys=[f"trial:{nxt['key']}"])
        fol[str(entry_id)] = p
        self.core.play._write_followups(fol)
        self.emit("notify", ("Trying the next idea", f"{e.title} still crashed after {max(1, played // 60)} min "
                             f"with “{cur.get('title')}” — undone. Next session: “{nxt['title']}”."))

    def _real_start_difference(self, entry_id: int, base: dict) -> dict | None:
        """The current setup ran in the test copy but the game's real starts fail: what is different?"""
        from ezgd.library import history
        rs = history.runs(self.paths.logs / f"game-{entry_id}.log", limit=3)
        if not rs or not rs[-1].failed:
            return None
        last = rs[-1]
        e = self.library.get(entry_id)
        if last.facet("overlay") in ("full", "friends list") and "no_steam_overlay" not in e.compat_config.fixes:
            how = "started through Steam with the overlay" if last.facet("through_steam") else "with the Steam overlay"
            return {"title": "The Steam overlay stops this game",
                    "text": f"In the test (no Steam overlay) the game runs; your real starts, {how}, fail — so the "
                            "overlay is the difference. It is switched off for this game now.",
                    "fix": ("enable_fix", "no_steam_overlay")}
        if str(base.get("prefix", "")).startswith("a fresh prefix"):
            return {"title": "The test used a fresh prefix",
                    "text": "This test used a fresh prefix. Check the original prefix and Proton version "
                            "before rebuilding. The test alone cannot establish damage."}
        return {"title": "It runs in the test",
                "text": "The game ran in the test copy with exactly its current setup, but failed when you started "
                        "it — often something passing (Steam not signed in yet, a first-start setup that has "
                        "finished now)."}

    # ------------------------------------------------- other DXVK / VKD3D versions (ezgd.library.dxlayers)
    async def layer_variants(self, entry_id: int, module: str) -> list[tuple[str, str]]:
        """The crash is inside a DirectX translation layer: Proton variants of the game's Proton with other
        versions of that layer — made (downloaded, verified, linked) on first use. [(Proton name, version)]."""
        from ezgd.downloads.models import DownloadKind, DownloadTask
        from ezgd.library import dxlayers
        kind = dxlayers.kind_for_module(module)
        e = self.library.get(entry_id)
        proton = self.library._proton_for(e)
        if kind is None or proton is None or dxlayers.base_of(proton.path) is not None:
            return []
        try:
            res = await self.core.fetcher.get(dxlayers.releases_url(kind), ttl=12 * 3600, max_bytes=2 * 1024 * 1024,
                                         headers={"Accept": "application/vnd.github+json"})
        except Exception as exc:
            log.info("%s releases unavailable: %s", kind, exc)
            return []
        if res.status != 200:
            return []
        bundled = dxlayers.bundled_version(proton.path, kind)
        out = []
        root = self.paths.data / "dxlayers"
        root.mkdir(parents=True, exist_ok=True)
        for rel in dxlayers.pick(dxlayers.parse_releases(kind, res.body), bundled):
            name = dxlayers.variant_name(proton.name, kind, rel["version"])
            if any(p.name == name for p in self.library.protons()):
                out.append((name, rel["version"]))
                continue
            try:
                task = DownloadTask(id=None, kind=DownloadKind.HTTP, title=rel["name"], uri=rel["url"],
                                    dest_dir=str(self.paths.cache / "dxlayers"), filename=rel["name"],
                                    expected_checksum=f"sha256:{rel['sha256']}")
                path = await self.core.http_engine.run(task, lambda _t: None, lambda _t: None)
                layer = await asyncio.to_thread(dxlayers.unpack, Path(path), kind, rel["version"], root)
                Path(path).unlink(missing_ok=True)
                await asyncio.to_thread(dxlayers.make_variant, proton.path, proton.name, kind, rel["version"], layer,
                                        self.paths.data / "proton-variants")
                out.append((name, rel["version"]))
                log.info("made %s (the game's crash is inside %s)", name, module)
            except Exception as exc:
                log.warning("could not prepare %s %s: %s", kind, rel["version"], exc)
        if out:
            self.library.protons(refresh=True)
        return out

    async def _layer_suspects(self, entry_id: int, cur) -> list:
        from ezgd.library import dxlayers, tracer
        c = cur.crash
        gpu = next((e for e in cur.serious() if e.kind == "gpu"), None)
        if c is not None and c.module and dxlayers.kind_for_module(c.module) is not None:
            module, why, expect = c.module, f"The crash is inside {c.module}, part of {{label}}; another version of it " \
                                            "often starts a game the bundled one crashes in.", {}
        elif gpu is not None and (cur.loaded("d3d12.dll") or cur.loaded("d3d11.dll")):
            # the driver faulted on the game's GPU work: that work is what DXVK / VKD3D-Proton made of its DirectX
            module = "d3d12.dll" if cur.loaded("d3d12.dll") else "d3d11.dll"
            why = f"The graphics driver reported a GPU fault ({gpu.code}) on the game's work, which {{label}} " \
                  "translates from DirectX; another version translates it differently."
            expect = {"no_system": "gpu"}
        else:
            return []
        label = dxlayers.KINDS[dxlayers.kind_for_module(module)]["label"]
        out = []
        for name, version in await self.layer_variants(entry_id, module):
            out.append(tracer.Suspect(f"layer:{name}", f"Use {label} {version}", why.format(label=label), 0.55,
                                      expect=expect, overrides={"proton_version": name}))
        return out
