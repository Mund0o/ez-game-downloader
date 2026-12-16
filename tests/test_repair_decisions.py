"""Simulated games, real repair search and follow-up handling."""
import json

import pytest

from test_release_fixes import core, install  # noqa: F401
from ezgd.library import repairs


@pytest.mark.parametrize("case", ["unchanged", "second_black", "exception", "nonzero", "cancel", "working"])
async def test_verification(core, tmp_path, monkeypatch, case):
    e, _ = install(core, tmp_path, {})
    calls = []

    async def diagnosis(*args, **kwargs):
        fix = {"label": "Runtime", "kind": "winetricks", "value": "vcrun2022"}
        findings = [] if case in ("unchanged", "cancel") else [
            {"title": "Runtime", "key": "missing", "confidence": 0.95, "fixable": True, "fix": fix}]
        return {"findings": findings, "summary": "synthetic", "suggest_diagnostic_run": case == "cancel"}

    def installer(*args, **kwargs):
        if case == "exception":
            raise RuntimeError("simulated failure")
        return int(case == "nonzero")

    def trial(eid, cand, n, cancel=None, **kw):
        calls.append(cand["label"])
        if case == "cancel":
            cancel.set()
        stuck = case == "second_black" and len(calls) >= 2
        return dict(cand, outcome="ran", seconds=45, stuck=stuck, frames=not stuck,
                    picture="black" if stuck else "menu", detail="black" if stuck else "menu")

    monkeypatch.setattr(core, "diagnose_game", diagnosis)
    monkeypatch.setattr(core.library, "run_trial", trial)
    monkeypatch.setattr(core.library, "run_winetricks", installer)
    monkeypatch.setattr(core.library, "trial_candidates", lambda *a, **k: [])
    v = await core.fix_my_game(e.id)
    assert (v["status"] == "fixed") == (case == "working")
    if case in ("exception", "nonzero"):
        assert v["failures"] and not v["applied"] and not core._followups()
    if case == "cancel":
        assert v["status"] == "cancelled" and len(calls) == 1


async def test_followup(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    core.settings.set("crash_reports", False)
    for code, seconds, expected in [(0, 15, []), (1, 80, [False]), (1, 120, [False]), (None, 65, []),
                                    (-15, 30, []), (0, 300, [True])]:
        core._expect_followup(e.id, "a change")
        records = []
        with monkeypatch.context() as m:
            m.setattr(core, "_record_outcome", lambda title, worked, *a: records.append(worked))
            core._game_exited(e.id, code, seconds)
        assert records == expected and bool(core._followups()) == (not expected)
    core._expect_followup(e.id, "a change")
    await core.record_outcome(e.id, False)
    core._game_exited(e.id, 0, 300)
    assert core.fix_stats()["fixed"] == 0


@pytest.mark.parametrize("case", ["single", "second", "pair", "stuck", "flaky", "none"])
async def test_repair_search(core, tmp_path, monkeypatch, case):
    e, _ = install(core, tmp_path, {})
    calls = []

    async def diagnosis(*args, **kw):
        return {"findings": [], "summary": "synthetic", "suggest_diagnostic_run": False}

    cands = [dict(label="current", overrides={}), dict(label="DX11", overrides={"launch_args": "-dx11"}),
             dict(label="window", overrides={"launch_args": "-windowed"})]

    def trial(eid, cand, n, cancel=None, **kw):
        args = cand["overrides"].get("launch_args", "")
        calls.append(args)
        if case == "pair":
            works = "-dx11" in args and "-windowed" in args
        else:
            works = case != "none" and args == ("-dx11" if case == "single" else "-windowed")
        stuck = case == "stuck" and args == "-dx11"
        ok = works or (case == "flaky" and args == "-dx11" and calls.count(args) == 1)
        return dict(cand, outcome="ran" if ok or stuck else "crashed", seconds=45 if ok or stuck else 2,
                    stuck=stuck, picture="black" if stuck else "menu" if ok else None, frames=ok, detail="test")

    monkeypatch.setattr(core, "diagnose_game", diagnosis)
    monkeypatch.setattr(core.library, "run_trial", trial)
    monkeypatch.setattr(core.library, "trial_candidates", lambda *a, **k: cands)
    v = await core.fix_my_game(e.id)
    saved = core.library.get(e.id).launch_args
    if case == "none":
        assert v["status"] == "not_fixed" and not saved
    else:
        assert v["status"] == "fixed" and calls.count(saved) == 2
        assert ("-dx11" in saved) == (case in ("pair", "single"))
        assert ("-windowed" in saved) == (case != "single")


async def test_config_undo(core, tmp_path):
    e, root = install(core, tmp_path, {"a.ini": b"original", "b.ini": b"old"})
    core._config_undo = {e.id: (1, {})}
    for name in ("a.ini", "b.ini"):
        await core.apply_fix(e.id, "write_file", json.dumps({"path": str(root / name), "content": "new"}))
    (root / "b.ini").write_text("player edit")
    assert "b.ini" in await core.undo_fix_my_game(e.id, {"at": 1})
    assert (root / "a.ini").read_bytes() == b"original"
    assert (root / "b.ini").read_text() == "player edit"
    assert not repairs.passed(dict(outcome="ran", picture="black"))


def test_startup_and_pair_conflicts():
    from ezgd.library.manager import merge_overrides
    assert repairs.startup("unknown", ["game window opened"], None) == "unconfirmed"
    assert repairs.startup("menu", [], True) == "menu"
    assert repairs.startup("frozen", ["game loaded"], True) == "unconfirmed"
    assert merge_overrides({"launch_args": "-dx11"}, {"launch_args": "-dx12"}) is None
    assert merge_overrides({"edits": [{"path": "a", "key": "x", "value": 1}]},
                           {"edits": [{"path": "a", "key": "x", "value": 0}]}) is None


async def test_slow_game_gets_long_confirmation(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    calls = []

    def trial(eid, cand, n, cancel=None, **kw):
        seconds = kw.get("seconds", 45)
        calls.append(seconds)
        return dict(cand, outcome="ran", seconds=seconds, progress=["graphics started"], stuck=seconds < 60,
                    picture="menu" if seconds >= 60 else "unknown", detail="starting")

    monkeypatch.setattr(core.library, "run_trial", trial)
    async with core._testing(e.id):
        results = await core._run_candidates(e.id, [dict(label="one", overrides={"launch_args": "-windowed"})],
                                             stop_on_success=True)
    assert results[0]["confirmed"]
    assert calls == [45, core.PATIENT_SECONDS, core.PATIENT_SECONDS]


async def test_trial_engine_log_and_incomplete_checks(core, tmp_path, monkeypatch):
    from ezgd.library import diagnose
    e, _ = install(core, tmp_path, {})
    seen = []

    def broken(context):
        seen.append(context.engine_log)
        raise OSError("simulated check failure")

    monkeypatch.setattr(diagnose, "RULES", [broken])
    d = diagnose.diagnose(e, tmp_path / "pref", tmp_path / "log", protons=[], proton_name="",
                          evidence={"extra": "Main menu shown", "text": "trial"})
    assert seen == ["Main menu shown"]
    assert "Incomplete diagnosis" in d.summary and d.findings[0].key == "rule-error:broken"


def test_digital_pad_and_recent_session(tmp_path):
    from ezgd.library import probes, controller_log
    from ezgd.platform import gamepads
    caps = tmp_path / "device" / "capabilities"
    caps.mkdir(parents=True)
    (caps / "key").write_text(hex((1 << gamepads.BTN_JOYSTICK) | sum(1 << code for code in gamepads.BTN_DPAD))[2:])
    (caps / "abs").write_text("0")
    assert gamepads.is_gamepad(tmp_path) and probes._is_pad(tmp_path / "device")
    events = [(1, ev, {}) for ev in ("direct", "timeout", "exit", "steam", "lost", "retry", "present", "exit")]
    notes = controller_log.game_diagnosis({"profile": "native", "events": events})
    assert "Virtual gamepad disappeared" in notes[1] and "not ready" not in notes[1]
