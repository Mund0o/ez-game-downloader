"""Around playing: the checks before a game's first start, watching while it runs, and what a session says afterwards.

A new game is started once, out of sight. While games run, a freeze is noticed and its threads are read. When one
ends, its crash is kept, and the repair it was started with is judged: it helped, it did not (undone when the game
failed at once), or the session says nothing about it. What helped is remembered and ranks later suggestions."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from pathlib import Path

from ezgd.core.fsutil import save_json as _save_json
from ezgd.core.part import CorePart
from ezgd.library import gameplay, repair_state, repairs, script_repair
from ezgd.library.manager import LibraryError
from ezgd.library.models import LibraryEntry
from ezgd.sources.base import SourceError

log = logging.getLogger(__name__)


def _exe_ticks(pids: list[int]) -> int | None:
    """Processor time (clock ticks) used so far by a game's Windows processes (wineserver and Wine's own services
    left out); None when there are none."""
    total, found = 0, False
    for pid in pids:
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace").lower()
            if ".exe" not in cmd or any(x in cmd for x in ("wineserver", "services.exe", "winedevice", "plugplay",
                                                           "svchost", "explorer.exe", "rpcss", "tabtip", "xalia")):
                continue
            f = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            total += int(f[11]) + int(f[12])
            found = True
        except (OSError, ValueError, IndexError):
            continue
    return total if found else None


class PlayWatch(CorePart):
    def __init__(self, core):
        super().__init__(core)
        self._play_checks: dict[int, gameplay.Watch] = {}   # running games whose repair is watched for 20 minutes
        self._freezes: dict[int, dict] = {}            # games that seem / were said to be frozen: their threads
        self._cpu_hist: dict[int, list] = {}           # running games' processor time (the freeze watch)
        self._net_ports: dict[int, set] = {}           # the ports running games listen on (ezgd.library.netprobe)
        self._investigating = False                    # a new game is being checked
        self._preflight_cache: dict[int, tuple] = {}

    def _outcomes_path(self) -> Path:
        return self.paths.data / "fix_outcomes.json"

    def _write_followups(self, d: dict) -> None:
        try:
            _save_json(self._followup_path(), d)
        except OSError:
            pass

    def _followup_path(self) -> Path:
        return self.paths.data / "fix_followup.json"

    def _followups(self) -> dict:
        try:
            d = json.loads(self._followup_path().read_text("utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _expect_followup(self, entry_id: int, what: str, keys: list[str] | None = None) -> None:
        d = self._followups()
        prev = d.get(str(entry_id), {})
        attempt = getattr(self.core.fixing, "_attempt", None)
        if prev.get("attempt") != attempt:
            prev = {}
        whats = [w for w in prev.get("what", []) if w != what][-4:] + [what]
        all_keys = [k for k in prev.get("keys", []) if k not in (keys or [])][-8:] + list(keys or [])
        symptom = self.core.fixing._attempt_symptom if attempt else getattr(self.library, "trial_symptom", "")
        d[str(entry_id)] = {"what": whats, "keys": all_keys, "at": time.time(),
                            "needs_player": symptom not in ("", "no_start"), "symptom": symptom,
                            "attempt": attempt}
        try:
            _save_json(self._followup_path(), d)
        except OSError:
            pass

    async def mark_gameplay(self, entry_id):
        elapsed = self.library.session_seconds(entry_id)
        watch = self._play_checks.get(entry_id)
        if elapsed is None or watch is None:
            raise SourceError("No active play check for this game.")
        if watch.start is not None:
            return "Gameplay check already running."
        watch.entered(elapsed, "player")
        return "Watching gameplay for up to 20 minutes."

    async def _sample_play_checks(self):
        for eid in self.library.running_ids():
            if self.library.is_suspended(eid):
                continue
            elapsed = self.library.session_seconds(eid)
            if elapsed is None:
                continue
            watch = self._play_checks.get(eid)
            if watch is None:
                path = self.core.fixing._state_file(eid, "watch")
                if not path.is_file():
                    continue
                pending = repair_state.read(path)
                if (not pending.get("attempt") or time.time() - pending.get("at", 0) > 14 * 86400
                        or pending.get("setup") and pending["setup"] != repair_state.digest(
                            repairs.launch_settings(self.library.get(eid)))
                        or pending.get("build") and pending["build"] != repair_state.build(self.library.get(eid))):
                    path.unlink(missing_ok=True)
                    continue
                if pending.get("steam_verify"):
                    from ezgd.library import steamrun
                    session = steamrun.read_marker(self.library.running_dir, eid)
                    if not session or not session.get("shortcut"):
                        continue
                watch = gameplay.Watch(pending["attempt"], pending["symptom"], time.time() - elapsed,
                                       advanced=bool(pending.get("advanced") and script_repair.SUPER_DEEP_READY),
                                       previous_crash=pending.get("previous_crash", False))
                self._play_checks[eid] = watch
            if eid in self._freezes:
                state = watch.stall(elapsed)
                if state in ("freeze", "memory-pressure"):
                    watch.issues.add(state)
            if await asyncio.to_thread(watch.sample, self.library, self.library.get(eid), elapsed):
                await self._finish_play_check(eid, watch)

    async def _finish_play_check(self, entry_id, watch, ended=False, crashed=False):
        if ended:
            entry = self.library.get(entry_id)
            text = await asyncio.to_thread(gameplay.session_log, self.library, entry, watch.since)
            watch.observe(text)
        result = await asyncio.to_thread(watch.result, ended, crashed)
        if self._play_checks.get(entry_id) is not watch:
            return
        self._play_checks.pop(entry_id, None)
        path = self.core.fixing._state_file(entry_id, "watch")
        if repair_state.read(path).get("attempt") != watch.attempt:
            return
        repair_state.write(self.core.fixing._state_file(entry_id, "played"), result)
        path.unlink(missing_ok=True)
        message = gameplay.describe(result)
        if watch.symptom in ("controller", "online", "load_save"):
            message += ". Confirm the result in Diagnose → Repair history."
        if result["issues"] and watch.attempt:
            self.core.fixing._update_attempt(watch.attempt, "observed_issues", result["issues"])
        elif (result["timer"] in ("game", "player") and result["seconds"] >= gameplay.WINDOW
              and watch.symptom in ("", "no_start", "black_screen", "loading", "freeze")
              and self._matches_repair(entry_id, watch.attempt)):
            self.core.fixing._update_attempt(watch.attempt, "play_verified", True)
        self.emit("notify", ("Gameplay check finished", message))
        self.emit("library_changed", entry_id)

    def _game_exited(self, entry_id: int, code: int | None, played: int) -> None:
        """After a fix: did the next start work? Tell the user and count it (no need to answer "did it work?").
        Every session that ends in a crash or a freeze is kept (ezgd.library.crashes); a fix on trial for a crash
        while playing is judged by this session."""
        from ezgd.library.crashes import NORMAL_EXITS
        watch = self._play_checks.get(entry_id)
        if not watch:
            # The game can close before the first reaper tick.
            pending = repair_state.read(self.core.fixing._state_file(entry_id, "watch"))
            steam_exit = False
            if pending.get("steam_verify"):
                from ezgd.library import history
                last = history.runs(self.paths.logs / f"game-{entry_id}.log", limit=1)
                steam_exit = bool(last and last[-1].facet("through_steam"))
            if (pending.get("attempt") and (not pending.get("steam_verify") or steam_exit)
                    and time.time() - pending.get("at", 0) <= 14 * 86400
                    and (not pending.get("setup") or pending["setup"] == repair_state.digest(
                        repairs.launch_settings(self.library.get(entry_id))))
                    and pending.get("build") == repair_state.build(self.library.get(entry_id))):
                watch = gameplay.Watch(pending["attempt"], pending["symptom"], time.time() - played,
                                       advanced=bool(pending.get("advanced") and script_repair.SUPER_DEEP_READY),
                                       previous_crash=pending.get("previous_crash", False))
                self._play_checks[entry_id] = watch
        if watch:
            watch.update_time(played)
            self.core._soon(self._finish_play_check(entry_id, watch, ended=True, crashed=code not in NORMAL_EXITS))
        d = self._followups()
        trial = d.get(str(entry_id))
        if trial and trial.get("undo_code"):
            self.core._soon(self._rollback_failed_start(entry_id, trial["undo_code"]))
            return
        if trial and trial.get("crash_after") is not None:
            self.core._soon(self._after_play(entry_id, code, played, probation=trial))
            return
        if self.settings.settings.crash_reports:
            self.core._soon(self._after_play(entry_id, code, played, follow=trial))
            if trial:
                return  # wait for crash dumps and system events before crediting a clean exit
        self._finish_session(entry_id, code, played, d)

    def _matches_repair(self, entry_id, attempt):
        recent = self.core.fixing.repair_history(entry_id)["recent"]
        if not recent or recent[-1].get("id") != attempt:
            return False
        entry = self.library.get(entry_id)
        if recent[-1].get("environment"):
            from ezgd.library import advanced
            if advanced.drift(recent[-1]["environment"], advanced.environment(self.library, entry)):
                return False
        return (recent[-1].get("build") == repair_state.build(entry)
                and recent[-1].get("setup") == repair_state.digest(repairs.launch_settings(entry)))

    async def _rollback_failed_start(self, entry_id, attempt):
        """Roll back only our latest failed change and never overwrite newer settings."""
        try:
            if (self.core.fixing._testing_task or self.library.is_running(entry_id)
                    or not self._matches_repair(entry_id, attempt)):
                return
            row = self.core.fixing.repair_history(entry_id)["recent"][-1]
            scripts = script_repair.backups(self.paths.data, entry_id)
            automatic_failure = row.get("automatic") is False and "player" not in row
            player_failure = row.get("player") is False and row.get("confirmed_setup") is True
            if (scripts and attempt and repair_state.read(scripts[0]).get("attempt") == attempt
                    and not row.get("rolled_back") and (
                        automatic_failure and row.get("status") == "fixed"
                        or row.get("code_repair") and row.get("status") in ("fixed", "trying")
                        and (automatic_failure or player_failure))):
                message = await self.core.fixing.undo_script_repair(entry_id)
                self.emit("notify", ("Failed launch · repair undone", message))
                return
            if row.get("code_repair"):
                return
            backup = repair_state.read(self.core.fixing._state_file(entry_id, "undo")).get("before") or {}
            if (row.get("automatic") is not False or "player" in row or row.get("status") != "fixed"
                    or not backup.get("at") or row.get("started") != backup["at"]
                    or backup.get("executable") != self.library.get(entry_id).executable):
                return
            message = await self.core.fixing.undo_last_repair(entry_id)
            self.core.fixing._update_attempt(attempt, "rolled_back", True)
            self.emit("notify", ("Failed launch · repair undone", message))
            self.emit("library_changed", entry_id)
        except (OSError, SourceError, LibraryError):
            log.exception("Cannot undo failed launch settings")

    def _finish_session(self, entry_id, code, played, d, crashed=False):
        from ezgd.library.crashes import NORMAL_EXITS
        p = d.pop(str(entry_id), None)
        if not p or time.time() - p.get("at", 0) > 14 * 86400:
            if played < 60 and code not in (None, 0, -15, 143):
                self._explain_soon(entry_id, played, code)        # a failed start: say why right away
            return
        frozen = crashed or entry_id in self._freezes
        if code == 0 and not frozen and p.get("attempt"):
            watch = self._play_checks.get(entry_id)
            played_check = repair_state.read(self.core.fixing._state_file(entry_id, "played"))
            if (watch and watch.attempt == p["attempt"] and (watch.timer == "menu" or watch.issues)
                    or played_check.get("attempt") == p["attempt"] and played_check.get("timer") == "menu"):
                return  # A long stay at the menu is not a verified repair.
        if not frozen and code in NORMAL_EXITS and (code != 0 or played < 120 or p.get("needs_player")):
            return  # wait for a session that tells us more
        try:
            _save_json(self._followup_path(), d)
        except OSError:
            pass
        try:
            e = self.library.get(entry_id)
        except Exception:
            return
        what = " + ".join(p.get("what") or ["the fix"])
        keys = p.get("keys") or []
        if p.get("attempt"):
            if not self._matches_repair(entry_id, p["attempt"]):
                return
            row = self.core.fixing.repair_history(entry_id)["recent"][-1]
            if "player" in row or (code == 0 and not frozen and row.get("observed_issues")):
                return
            self.core.fixing._update_attempt(p["attempt"], "automatic", code == 0 and not frozen)
            rollback = code not in NORMAL_EXITS and played < 60
            if row.get("code_repair"):
                elapsed = played
                watch = self._play_checks.get(entry_id)
                if watch and watch.attempt == p["attempt"]:
                    elapsed = watch.seconds
                rollback = (frozen or code not in NORMAL_EXITS) and elapsed < gameplay.WINDOW and not row.get("play_verified")
            if rollback:
                self.core._soon(self._rollback_failed_start(entry_id, p["attempt"]))
        if code == 0 and not frozen:
            self._record_outcome(e.title, True, p.get("what") or [], keys, e)
            self.emit("notify", ("The game ran", f"{e.title} ran for {max(1, played // 60)} min after {what}. "
                                                   "The assistant remembers what helped."))
        else:
            self._record_outcome(e.title, False, p.get("what") or [], keys, e)
            self.emit("notify", ("Still not working", f"{e.title} stopped again after {played}s (after {what}). "
                                                      "Open Diagnose: it has analysed this run and has the next "
                                                      "suggestion — or press “Try fixes for me”."))

    # ------------------------------------------------- crashes and freezes while playing (ezgd.library.crashes)
    FREEZE_IDLE_SECONDS = 60             # no processor time at all for this long: probably frozen
    LATE_CRASH_SECONDS = 60              # a crash after this long is one a test start cannot show

    async def _after_play(self, entry_id: int, code: int | None, played: int,
                          probation: dict | None = None, follow: dict | None = None) -> None:
        from ezgd.library import crashes
        from ezgd.platform import machine
        await asyncio.sleep(1.0)                                   # (the exit line is written first)
        try:
            e = self.library.get(entry_id)
        except Exception:
            return
        freeze = self._freezes.pop(entry_id, None)
        kind = "freeze" if freeze and code in crashes.NORMAL_EXITS else "crash"
        try:                       # the kernel / graphics driver's view of the session, into its log (before reading it)
            events, sys_text = await asyncio.to_thread(self.library._system_log, entry_id, time.time() - played - 30)
            if events or (sys_text and code not in (0, None)):
                with open(self.paths.logs / f"game-{entry_id}.log", "a", encoding="utf-8") as fh:
                    fh.write(sys_text)
        except Exception:
            log.exception("reading the system log after playing failed")
        if self.library.measuring(entry_id):        # a measured session ("runs badly"): its log answers the request
            await asyncio.to_thread(self.library.play_measurement, entry_id)
        ports = self._net_ports.pop(entry_id, set())
        if ports:                                  # did the firewall turn away anyone trying to reach the game?
            try:
                from ezgd.library import netprobe
                found, _readable = await asyncio.to_thread(netprobe.read_blocks, time.time() - played - 30,
                                                           time.time(), ports)
                if found:
                    fw = await asyncio.to_thread(netprobe.firewall)
                    with open(self.paths.logs / f"game-{entry_id}.log", "a", encoding="utf-8") as fh:
                        fh.write(netprobe.marker({"kind": "session", "firewall": fw, "blocks": found[:5],
                                                  "ports": sorted(f"{p}/{proto}" for proto, p in ports)[:20]}))
            except Exception:
                log.exception("checking the firewall after playing failed")
        try:
            prof = await asyncio.to_thread(machine.profile)
            rec = await asyncio.to_thread(crashes.capture, self.paths.data, e, self.library.prefix_dir(entry_id),
                                          self.paths.logs / f"game-{entry_id}.log", code, played, kind=kind,
                                          freeze=freeze["snap"] if freeze else None, machine=prof)
        except Exception:
            log.exception("keeping the crash record failed")
            return
        if follow:
            pending = self._followups()
            if pending.get(str(entry_id)) == follow:
                self._finish_session(entry_id, code, played, pending, crashed=rec is not None)
        if probation is not None and self._followups().get(str(entry_id)) == probation:
            if rec is None and code in crashes.NORMAL_EXITS and code != 0:
                return
            if rec is None and code != 0:
                rec = {"kind": "error", "code": code, "played": played}
            await self.core.investigator._judge_trial_fix(entry_id, e, rec, played, probation)
            return
        if rec is not None and (played >= self.LATE_CRASH_SECONDS or kind == "freeze"):
            self.emit("notify", (f"{e.title} {'froze' if kind == 'freeze' else 'crashed'}",
                                 crashes.summary(rec)[:220] + ". The app kept what happened — Diagnose → "
                                 "“Fix my game” starts from it."))
            self.emit("library_changed", entry_id)

    def _late_crash(self, entry_id: int, symptom: str) -> dict | None:
        """The crash / freeze record to start from: the game's last session ended that way, minutes in."""
        from ezgd.library import crashes
        rec = crashes.latest(self.paths.data, entry_id, since=time.time() - 14 * 86400)
        if rec is None or (rec.get("played") or 0) < self.LATE_CRASH_SECONDS or symptom not in ("", "crash_later"):
            return None
        try:
            started_since = (self.paths.logs / f"game-{entry_id}.log").stat().st_mtime > rec["at"] + 60
        except OSError:
            started_since = False
        return None if started_since and symptom != "crash_later" else rec

    async def _watch_freezes(self) -> None:
        """A running game whose Windows processes used no processor time at all for a minute is probably frozen:
        what its threads were doing is kept now, while it hangs (once it is stopped there is nothing to read)."""
        from ezgd.library import crashes, netprobe
        now = time.monotonic()
        running = set(self.library.running_ids())
        for eid in list(self._cpu_hist):
            if eid not in running:
                self._cpu_hist.pop(eid, None)
        for eid in running:
            if eid in self.library._suspended:
                continue
            pids = await asyncio.to_thread(self.library.game_processes, eid)
            try:                                   # where friends would reach it: compared with the firewall's log
                ports = await asyncio.to_thread(lambda: netprobe.listening(netprobe.sockets(set(pids))))
                self._net_ports.setdefault(eid, set()).update(ports)
            except Exception:
                log.debug("reading the game's sockets failed", exc_info=True)
            if (self.library.session_seconds(eid) or 0) < 120:
                continue
            ticks = await asyncio.to_thread(_exe_ticks, pids)
            if ticks is None:
                continue
            hist = self._cpu_hist.setdefault(eid, [])
            hist.append((now, ticks))
            del hist[:-40]
            old = [t for t in hist if now - t[0] >= self.FREEZE_IDLE_SECONDS]
            if not old:
                continue
            idle = old[-1][1] == ticks
            if idle and (watch := self._play_checks.get(eid)) and watch.advanced:
                state = watch.stall(self.library.session_seconds(eid) or 0)
                if state in ("loading-progress", "shader-compilation"):
                    continue
            if idle and eid not in self._freezes:
                snap = await asyncio.to_thread(crashes.snapshot, pids)
                self._freezes[eid] = {"at": time.time(), "snap": snap}
                try:
                    title = self.library.get(eid).title
                except Exception:
                    title = "The game"
                log.info("%s seems frozen: %s", title, snap.get("verdict"))
                self.emit("notify", (f"{title} seems frozen", "It has used no processor time for a minute. If it "
                                     "is stuck, stop it (Library → Stop): the app keeps what its threads were doing."))
            elif not idle and eid in self._freezes and not self._freezes[eid].get("reported"):
                self._freezes.pop(eid, None)                       # it came back by itself

    # ------------------------------------------------- checking a new game before its first start (all hidden)
    NEW_GAME_WAIT = 6 * 3600             # how long a check waits for no game to be running

    def _checks_path(self) -> Path:
        return self.paths.data / "new_game_checks.json"

    def new_game_checks(self) -> dict:
        try:
            d = json.loads(self._checks_path().read_text("utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _set_check(self, entry_id: int, **state) -> None:
        d = self.new_game_checks()
        d[str(entry_id)] = {**d.get(str(entry_id), {}), **state, "at": time.time()}
        try:
            _save_json(self._checks_path(), d)
        except OSError:
            pass
        self.emit("library_changed", entry_id)

    async def check_new_game(self, entry_id: int) -> dict | None:
        """A newly installed game is started once, hidden and muted, before anyone presses Play: if its picture
        shows it reaching its menu (or it keeps running), it is ready; if not, the investigator follows the error
        — also hidden — and keeps the fix. Only while no game is played; a game started meanwhile stops it."""
        from ezgd.platform import hidden
        from ezgd.platform.launcher import is_windows_binary
        s = self.settings.settings
        e = self.library.get(entry_id)
        if not (s.check_new_games and s.hidden_tests and hidden.available() and e.executable
                and is_windows_binary(Path(e.executable))):
            return None
        if await asyncio.to_thread(self.core.post.missing_parts, e):
            return None                               # (checked when its extraction has finished)
        if self.new_game_checks().get(str(entry_id), {}).get("status") in ("ready", "fixed", "changed", "problem"):
            return None
        self._set_check(entry_id, status="waiting", detail="checked as soon as no game is running")
        waited = 0
        while self.library.running_ids() or self._investigating or getattr(self.core.fixing, "_testing_task", None):
            if waited >= self.NEW_GAME_WAIT:
                self._set_check(entry_id, status="skipped", detail="a game was running the whole time")
                return None
            await asyncio.sleep(30)
            waited += 30
        self._investigating = True
        self.core.fixing._trial_cancel = threading.Event()
        guard = asyncio.get_running_loop().create_task(self._stop_check_when_played())
        started = time.monotonic()
        try:
            self._set_check(entry_id, status="checking", detail="a quick look, out of sight")
            fixed = await self._quick_static_fixes(entry_id)
            if self.core.fixing._trial_cancel.is_set():
                self._set_check(entry_id, status="waiting", detail="Paused")
                self.core._soon(self._check_later(entry_id))
                return None
            r = await asyncio.to_thread(self.library.run_trial, entry_id, {"label": "First check", "overrides": {}},
                                        1, self.core.fixing._trial_cancel, hidden=True, seconds=self.QUICK_SECONDS, early=True)
            if self.core.fixing._trial_cancel.is_set():
                self._set_check(entry_id, status="waiting", detail="paused — a game was started")
                self.core._soon(self._check_later(entry_id))
                return None
            took = int(time.monotonic() - started)
            if repairs.passed(r):
                detail = r["detail"] + (f" (after: {'; '.join(fixed)})" if fixed else "")
                self._set_check(entry_id, status="ready", detail=detail, seconds=took,
                                picture=r.get("picture_file"))
                self.emit("notify", ("Checked: ready to play", f"{e.title} was started once, out of sight: "
                                     f"{detail}."))
                return {"status": "ready"}
            # it failed: one quick read of that start — a common cause with strong evidence is set right away
            ev = self.library.trial_evidence.get(entry_id, {}).get(1)
            guess = await self._quick_cause(entry_id, ev) if ev else None
            took = int(time.monotonic() - started)
            if guess is not None:
                title, why = guess
                self._set_check(entry_id, status="changed", detail=f"{title} — {why} (set without a second test: "
                                f"start it to see; Fix my game checks in depth)", seconds=took)
                self.emit("notify", (f"{e.title} · change awaiting a test", f"Its first start failed "
                                     f"({r['detail']}). Common cause found and set: {title}."))
                return {"status": "changed", "kept": title}
            self._set_check(entry_id, status="problem", detail=r["detail"] + " — press Fix my game for a full check",
                            seconds=took)
            self.emit("notify", (f"{e.title}: its first start failed", f"{r['detail'][:200]}. Diagnose → Fix my game "
                                 "looks into it in depth."))
            return {"status": "problem"}
        except Exception as exc:
            log.exception("checking the new game failed")
            self._set_check(entry_id, status="error", detail=str(exc)[:200])
            return None
        finally:
            guard.cancel()
            self._investigating = False

    QUICK_SECONDS = 25                   # the new-game check's one start (it ends at the menu, or on a failure)
    QUICK_KINDS = ("enable_fix", "set_overrides", "proton", "set_executable")   # quick to set, quick to undo

    async def _quick_static_fixes(self, entry_id: int) -> list[str]:
        """Common problems seen without starting the game (the game's own loader DLLs Wine would replace, a Proton
        without a DLL the game imports, the wrong executable): set when the evidence is strong."""
        d = await asyncio.to_thread(self.library.diagnose, entry_id, None, False)
        done = []
        for f in d["findings"]:
            fx = f.get("fix") or {}
            if self.core.fixing._trial_cancel.is_set():
                break
            if f["confidence"] >= 0.85 and fx.get("kind") in self.QUICK_KINDS and len(done) < 2:
                try:
                    await self.core.fixing.apply_fix(entry_id, fx["kind"], fx["value"])
                    done.append(fx.get("label") if fx.get("label") not in (None, "Apply") else f["title"])
                except Exception as exc:
                    log.info("quick fix %s not set: %s", fx.get("kind"), exc)
        return done

    async def _quick_cause(self, entry_id: int, ev: dict) -> tuple[str, str] | None:
        """The failed first start, read once: a common cause with strong evidence (a replaced loader, a Proton
        lacking a DLL, the game's own error naming a setting) is set; anything deeper is left to Fix my game."""
        from ezgd.library import tracer
        e = self.library.get(entry_id)
        cur = self.core.investigator._trace(ev, Path(e.executable))
        _chain, suspects = tracer.follow(cur, e)
        suspects += self.core.investigator._recall(cur, None, e)
        for sx in sorted(suspects, key=lambda x: -x.confidence):
            ov = sx.changes(e)
            if sx.confidence < 0.88 or not ov or ov.get("winetricks") or ov.get("registry") or ov.get("edits"):
                continue
            if self.core.fixing._trial_cancel.is_set():
                return None
            await self.core.fixing.apply_trial(entry_id, ov, sx.gen_id)
            return sx.title, sx.why
        return None

    async def new_game_check(self, entry_id: int) -> dict:
        """The new-game check's state for the Library: waiting | checking | ready | fixed | problem | …"""
        return self.new_game_checks().get(str(entry_id), {})

    async def _check_later(self, entry_id: int) -> None:
        await asyncio.sleep(300)
        await self.check_new_game(entry_id)

    async def _stop_check_when_played(self) -> None:
        """A game started while a new game is checked: the check stops (it continues later)."""
        while True:
            await asyncio.sleep(2)
            if self.library.running_ids():
                self.core.fixing._trial_cancel.set()
                return

    async def report_freeze(self, entry_id: int) -> str:
        """The user says the game froze: keep what its threads are doing, then stop it."""
        from ezgd.library import crashes
        pids = await asyncio.to_thread(self.library.game_processes, entry_id)
        snap = await asyncio.to_thread(crashes.snapshot, pids)
        self._freezes[entry_id] = {"at": time.time(), "snap": snap, "reported": True}
        await asyncio.to_thread(self.library.stop, entry_id)
        return snap.get("verdict") or "Kept what the game was doing."

    def _explain_soon(self, entry_id: int, played: int, code) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self.core._soon(self._explain_failure(entry_id, played, code))

    async def _explain_failure(self, entry_id: int, played: int, code) -> None:
        """A game stopped within a minute: analyse that run now and put the likely cause into the notification."""
        await asyncio.sleep(1.5)                                   # the exit line is written first
        try:
            e = self.library.get(entry_id)
            d = await self.core.fixing.diagnose_game(entry_id)
        except Exception as exc:
            log.info("explaining the failed start of %s failed: %s", entry_id, exc)
            return
        top = next((f for f in d["findings"] if f["confidence"] >= 0.5 and not f["key"].startswith("exit:")), None)
        why = (f"Likely cause: {top['title']}." + (f" Fix: “{top['fix']['label']}” in Diagnose." if top.get("fix")
                                                   else "")) if top else \
            "No clear cause in the log — Diagnose can investigate it automatically."
        self.emit("notify", (f"{e.title} stopped after {played}s", f"Exit code {code}. {why}",
                             {"diagnose": entry_id}))

    PREFLIGHT_KEYS = ("predicted-dll", "predicted-file", "redist", "steam-ref-runtime", "onlinefix-missing",
                      "override-missing", "bitness", "fix-archive:", "crack-folder:", "emulator", "integrity",
                      "advisor:")

    async def preflight(self, entry_id: int) -> list[dict]:
        """Problems that can be seen without starting the game (missing runtimes, a fix not in the folder, damaged
        files …), for the Library's "before you play" hint. Cached per game until its files or prefix change."""
        e = self.library.get(entry_id)
        if not e.executable or not Path(e.executable).is_file():
            return []
        from ezgd.library.diagnose import installed_verbs
        pfx = self.library.prefix_dir(entry_id)
        try:
            key = (e.executable, Path(e.executable).stat().st_mtime, len(installed_verbs(pfx)),
                   e.compat_config.dll_overrides, tuple(e.compat_config.fixes))
        except OSError:
            return []
        cache = self._preflight_cache
        if cache.get(entry_id, (None,))[0] == key:
            return cache[entry_id][1]
        try:
            d = await self.core.fixing.diagnose_game(entry_id)
        except Exception as exc:
            log.info("pre-flight check of %s failed: %s", e.title, exc)
            return []
        out = [f for f in d["findings"] if f.get("fix") and f["key"].startswith(self.PREFLIGHT_KEYS)
               and f["confidence"] >= (0.45 if f["key"].startswith(("redist", "steam-ref")) else 0.6)]
        cache[entry_id] = (key, out[:3])
        return out[:3]

    def _record_outcome(self, title: str, worked: bool, actions: list[str], keys: list[str] | None = None,
                        entry: LibraryEntry | None = None) -> None:
        p = self._outcomes_path()
        try:
            recs = json.loads(p.read_text("utf-8"))
        except (OSError, ValueError):
            recs = []
        rec = {"game": title, "worked": worked, "actions": actions, "at": time.time(), "auto": True}
        if keys:
            rec["keys"] = list(keys)
        if entry is not None:
            rec.update(self._outcome_context(entry))
        recs.append(rec)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            _save_json(p, recs[-2000:])
        except OSError:
            pass

    # ------------------------------------------------------------- learning from fix outcomes
    @staticmethod
    def _override_keys(overrides: dict) -> list[str]:
        keys = []
        c = overrides.get("compat") or {}
        keys += [f"option:{o}" for o in c.get("options", [])]
        keys += [f"enable_fix:{f}" for f in c.get("fixes", [])]
        if c.get("dll_overrides"):
            keys.append(f"set_overrides:{c['dll_overrides']}")
        if overrides.get("proton_version"):
            keys.append(f"proton:{overrides['proton_version']}")
        keys += [f"winetricks:{v}" for v in overrides.get("winetricks") or []]
        if overrides.get("executable"):
            keys.append("set_executable")
        if overrides.get("launch_args"):
            keys.append(f"launch_args:{overrides['launch_args']}")
        return keys

    def _outcome_context(self, e: LibraryEntry) -> dict:
        ctx = {"hardware": repair_state.hardware(), "entry": getattr(e, "id", None), "source": getattr(e, "source", None),
               "steam_app_id": getattr(e, "steam_app_id", None)}
        exe = getattr(e, "executable", None)
        if exe:
            try:
                from ezgd.library.diagnose import engine_of
                ctx["engine"] = engine_of(Path(exe))
            except Exception:
                pass
        return ctx

    def _apply_learning(self, e: LibraryEntry, findings: list[dict]) -> None:
        """What the app saw on this computer: a fix that did not help this game ranks lower; one that helped other
        games (the same engine or crack) ranks higher. Each adjusted finding says why."""
        try:
            recs = json.loads(self._outcomes_path().read_text("utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(recs, list) or not findings:
            return
        ctx = self._outcome_context(e)
        failed_here: set[str] = set()
        failed_elsewhere: dict[str, set[str]] = {}
        helped: dict[str, set[str]] = {}
        similar: dict[str, set[str]] = {}
        for r in recs:
            if not isinstance(r, dict):
                continue
            if r.get("hardware") and r["hardware"] != ctx["hardware"]:
                # Older drivers, display sessions and GPU configurations are different experiments.
                continue
            same = r.get("game") == e.title or bool(e.steam_app_id and r.get("steam_app_id") == e.steam_app_id)
            for k in r.get("keys") or []:
                if same and not r.get("worked"):
                    failed_here.add(k)
                elif same and r.get("worked"):
                    failed_here.discard(k)
                elif not r.get("worked"):
                    title = r.get("game", "")
                    helped.get(k, set()).discard(title)
                    similar.get(k, set()).discard(title)
                    failed_elsewhere.setdefault(k, set()).add(title)
                else:
                    failed_elsewhere.get(k, set()).discard(r.get("game", ""))
                    helped.setdefault(k, set()).add(r.get("game", ""))
                    if (ctx.get("engine") and r.get("engine") == ctx["engine"]) or \
                            (ctx.get("source") and r.get("source") == ctx["source"]):
                        similar.setdefault(k, set()).add(r.get("game", ""))
        changed = False
        for f in findings:
            fx = f.get("fix")
            if not fx:
                continue
            k = f"{fx.get('kind')}:{fx.get('value')}"
            f["evidence_score"] = f["confidence"]
            if k in failed_here:
                f["confidence"] = round(f["confidence"] * 0.5, 2)
                f["learned"] = "You tried this for this game before — it did not help."
                changed = True
            elif failed_elsewhere.get(k):
                losses, wins = len(failed_elsewhere[k]), len(helped.get(k, ()))
                # Shrink sparse evidence toward zero, with a cap on its influence.
                delta = 0.20 * (wins - losses) / (wins + losses + 3)
                f["confidence"] = round(max(0.01, min(0.97, f["confidence"] + delta)), 2)
                f["learned"] = f"Other games on this PC recorded {wins} successes and {losses} failures."
                changed = True
            elif helped.get(k):
                n_sim = len(similar.get(k, ()))
                n = len(helped[k])
                f["confidence"] = round(min(0.97, f["confidence"] + min(0.15, 0.05 * n + 0.03 * n_sim)), 2)
                like = " like this one" if n_sim else ""
                f["learned"] = f"This fixed {n} other game{'s' if n != 1 else ''}{like} on this computer."
                changed = True
        if changed:
            findings.sort(key=lambda f: -f["confidence"])
