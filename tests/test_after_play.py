"""What the app concludes from a session (ezgd/core/play_watch.py): a repair that failed right away is undone — and
never when that would throw away something the player did, or when the session says nothing about it."""

import asyncio
import time

import pytest

from ezgd.library import crashes
from test_features_v2 import wait_for
from test_release_fixes import core, install  # noqa: F401 — the shared AppCore fixture


@pytest.fixture
async def repaired(core, tmp_path, monkeypatch):  # noqa: F811
    """A game "Fix my game" has just repaired with -dx11; the next session decides."""
    core.settings.set("crash_reports", False)
    e, _ = install(core, tmp_path, {})

    async def diagnosis(*_a, **_k):
        return {"findings": [], "summary": "synthetic", "suggest_diagnostic_run": False}

    def trial(_eid, cand, n, cancel=None, **_kw):
        ok = cand["overrides"].get("launch_args") == "-dx11"
        return dict(cand, outcome="ran" if ok else "crashed", seconds=45 if ok else 2, stuck=False,
                    picture="menu" if ok else None, frames=ok, detail="test")
    with monkeypatch.context() as m:
        m.setattr(core.fixing, "diagnose_game", diagnosis)
        m.setattr(core.library, "run_trial", trial)
        m.setattr(core.library, "trial_candidates", lambda *a, **k: [
            dict(label="current", overrides={}), dict(label="DX11", overrides={"launch_args": "-dx11"})])
        v = await core.fixing.fix_my_game(e.id)
    assert v["status"] == "fixed" and core.library.get(e.id).launch_args == "-dx11"
    e.attempt = v["attempt"]
    return e


async def ends(core, e, code, played):  # noqa: F811
    """The session ends, and everything it sets off is done."""
    core.play._game_exited(e.id, code, played)
    await wait_for(lambda: not core._soon_tasks)


def row(core, e):  # noqa: F811
    return core.fixing.repair_history(e.id)["recent"][-1]


async def test_a_repair_that_fails_at_once_is_undone(core, repaired):  # noqa: F811
    await ends(core, repaired, 1, 5)
    assert core.library.get(repaired.id).launch_args == ""
    assert row(core, repaired)["automatic"] is False and row(core, repaired)["rolled_back"]
    await ends(core, repaired, 1, 5)                                  # (nothing left to undo a second time)
    assert core.library.get(repaired.id).launch_args == ""


@pytest.mark.parametrize("why", ["newer setting", "player said it works", "running again", "a test is running",
                                 "newer repair", "two weeks later"])
async def test_not_undone_when(core, repaired, monkeypatch, why):  # noqa: F811
    e, want = repaired, "-dx11"
    if why == "newer setting":
        want = "-dx11 -novid"
        core.library.update(e.id, launch_args=want)
    elif why == "player said it works":
        core.fixing._update_attempt(e.attempt, "player", True)
    elif why == "running again":
        monkeypatch.setattr(core.library, "is_running", lambda _i: True)
    elif why == "a test is running":
        monkeypatch.setattr(core.fixing, "_testing_task", object())
    elif why == "newer repair":
        core.play._expect_followup(e.id, "another change")
        d = core.play._followups()
        d[str(e.id)]["attempt"] = "someone-else"
        core.play._write_followups(d)
    elif why == "two weeks later":
        d = core.play._followups()
        d[str(e.id)]["at"] = time.time() - 15 * 86400
        core.play._write_followups(d)
        monkeypatch.setattr(core.play, "_explain_soon", lambda *a: None)
    await ends(core, e, 1, 5)
    assert core.library.get(e.id).launch_args == want and not row(core, e).get("rolled_back")


@pytest.mark.parametrize("code, played, judged", [(0, 300, True),        # it ran for minutes: it helped
                                                  (1, 80, False),        # it failed, but not at the start: kept
                                                  (0, 15, None),         # quit at once: says nothing …
                                                  (-15, 30, None), (None, 65, None)])          # … nor a stop
async def test_what_a_session_says_about_a_repair(core, repaired, code, played, judged):  # noqa: F811
    await ends(core, repaired, code, played)
    assert core.library.get(repaired.id).launch_args == "-dx11"
    assert row(core, repaired).get("automatic") is judged
    assert bool(core.play._followups()) == (judged is None)            # undecided: the next session is asked


async def test_a_reported_freeze_is_kept_before_the_game_is_stopped(core, repaired, monkeypatch):  # noqa: F811
    did = []
    monkeypatch.setattr(core.library, "game_processes", lambda _i: [11, 12])
    monkeypatch.setattr(crashes, "snapshot", lambda pids: did.append(("read", pids)) or {"verdict": "waits for a lock"})
    monkeypatch.setattr(core.library, "stop", lambda i: did.append(("stop", i)))
    assert await core.play.report_freeze(repaired.id) == "waits for a lock"
    assert did == [("read", [11, 12]), ("stop", repaired.id)]
    core.play._game_exited(repaired.id, -15, 300)                      # stopped by us — yet not "it ran fine"
    await wait_for(lambda: not core._soon_tasks)
    assert row(core, repaired)["automatic"] is False


async def test_a_game_using_no_processor_time_is_noticed_and_forgiven(core, repaired, monkeypatch):  # noqa: F811
    from ezgd.core import app_core
    eid, clock, ticks, said = repaired.id, [1000.0], [500], []
    core.set_emitter(lambda n, p: said.append(p[0]) if n == "notify" else None)
    monkeypatch.setattr(core.library, "running_ids", lambda: [eid])
    monkeypatch.setattr(core.library, "game_processes", lambda _i: [11])
    monkeypatch.setattr(core.library, "session_seconds", lambda _i: 600)
    monkeypatch.setattr(crashes, "snapshot", lambda _p: {"verdict": "hangs"})
    import sys
    where = sys.modules.get("ezgd.core.play_watch", app_core)
    monkeypatch.setattr(where, "_exe_ticks", lambda _p: ticks[0])
    monkeypatch.setattr(where.time, "monotonic", lambda: clock[0])
    for _ in range(3):
        await core.play._watch_freezes()
        clock[0] += 31
    assert [t for t in said if "seems frozen" in t] and eid in core.play._freezes
    ticks[0] += 50                                                     # it moves again
    await core.play._watch_freezes()
    assert eid not in core.play._freezes


async def test_a_new_games_check_makes_room_for_a_game_that_is_started(core, tmp_path, monkeypatch):  # noqa: F811
    from ezgd.platform import hidden
    e, _root = install(core, tmp_path, {}, exe="Game/Game.exe")
    monkeypatch.setattr(hidden, "available", lambda: True)
    later = []
    monkeypatch.setattr(core.play, "_check_later", lambda i: later.append(i) or asyncio.sleep(0))

    def trial(_eid, _cand, _n, cancel=None, **_kw):
        cancel.set()                                                   # (what _stop_check_when_played does)
        return {"outcome": "cancelled", "detail": ""}
    monkeypatch.setattr(core.library, "run_trial", trial)
    assert await core.play.check_new_game(e.id) is None
    assert (await core.play.new_game_check(e.id))["status"] == "waiting" and later == [e.id]
    assert not core.play._investigating
