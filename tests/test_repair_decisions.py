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

    monkeypatch.setattr(core.fixing, "diagnose_game", diagnosis)
    monkeypatch.setattr(core.library, "run_trial", trial)
    monkeypatch.setattr(core.library, "run_winetricks", installer)
    monkeypatch.setattr(core.library, "trial_candidates", lambda *a, **k: [])
    v = await core.fixing.fix_my_game(e.id)
    assert (v["status"] == "fixed") == (case == "working")
    if case in ("exception", "nonzero"):
        assert v["failures"] and not v["applied"] and not core.play._followups()
    if case == "cancel":
        assert v["status"] == "cancelled" and len(calls) == 1


async def test_followup(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    core.settings.set("crash_reports", False)
    for code, seconds, expected in [(0, 15, []), (1, 80, [False]), (1, 120, [False]), (None, 65, []),
                                    (-15, 30, []), (0, 300, [True])]:
        core.play._expect_followup(e.id, "a change")
        records = []
        with monkeypatch.context() as m:
            m.setattr(core.play, "_record_outcome", lambda title, worked, *a: records.append(worked))
            core.play._game_exited(e.id, code, seconds)
        assert records == expected and bool(core.play._followups()) == (not expected)
    core.play._expect_followup(e.id, "a change")
    await core.fixing.record_outcome(e.id, False)
    core.play._game_exited(e.id, 0, 300)
    assert core.fixing.fix_stats()["fixed"] == 0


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

    monkeypatch.setattr(core.fixing, "diagnose_game", diagnosis)
    monkeypatch.setattr(core.library, "run_trial", trial)
    monkeypatch.setattr(core.library, "trial_candidates", lambda *a, **k: cands)
    v = await core.fixing.fix_my_game(e.id)
    saved = core.library.get(e.id).launch_args
    if case == "none":
        assert v["status"] == "not_fixed" and not saved
    else:
        assert v["status"] == "fixed" and calls.count(saved) == 2
        assert ("-dx11" in saved) == (case in ("pair", "single"))
        assert ("-windowed" in saved) == (case != "single")


async def test_config_undo(core, tmp_path):
    e, root = install(core, tmp_path, {"a.ini": b"original", "b.ini": b"old"})
    core.fixing._config_undo = {e.id: (1, {})}
    for name in ("a.ini", "b.ini"):
        await core.fixing.apply_fix(e.id, "write_file", json.dumps({"path": str(root / name), "content": "new"}))
    (root / "b.ini").write_text("player edit")
    assert "b.ini" in await core.fixing.undo_fix_my_game(e.id, {"at": 1})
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
    async with core.fixing._testing(e.id):
        results = await core.fixing._run_candidates(e.id, [dict(label="one", overrides={"launch_args": "-windowed"})],
                                             stop_on_success=True)
    assert results[0]["confirmed"]
    assert calls == [45, core.investigator.PATIENT_SECONDS, core.investigator.PATIENT_SECONDS]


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


def test_shareable_report_is_allowlisted(tmp_path):
    from ezgd.library import repair_reports as reports
    secret = "/home/tester/secret?auth=credentials"
    d = {"symptom": "controller", "summary": secret, "controller_events": ["lost", secret, "retry"],
         "run": {"seconds": 80, "exit_code": 1, "description": secret},
         "findings": [{"title": secret, "fix": {"kind": "winetricks", "value": secret}, "confidence": 0.9}]}
    r = {"label": secret, "overrides": {"launch_args": secret}, "outcome": "ran", "picture": "black",
         "stuck": True, "detail": secret}
    text = reports.share_text(d, {"status": "not_fixed", "failures": [secret]}, [r])
    assert "secret" not in text and "launch options" in text and "stuck" in text and "retry" not in text
    assert "Virtual gamepad disappeared" in text and "Automatic reconnect" in text
    file = reports.save(tmp_path, text)
    assert file.read_text() == text and file != reports.save(tmp_path, text)
    assert file.stat().st_mode & 0o077 == 0


async def test_attempt_history_and_feedback(core, tmp_path, monkeypatch):
    from ezgd.library import repair_reports as reports
    from ezgd.sources.base import SourceError
    e, _ = install(core, tmp_path, {})

    async def diagnosis(*args, **kwargs):
        return {"summary": "setting", "findings": [{"key": "one", "title": "Windowed mode",
                "confidence": 0.9, "fixable": True, "explanation": "A display problem",
                "fix": {"kind": "launch_args", "value": "-windowed", "label": "Launch in a window"}}]}

    monkeypatch.setattr(core.fixing, "diagnose_game", diagnosis)
    first = await core.fixing.fix_my_game(e.id, "black_screen", test=False)
    assert first["status"] == "changed" and "A display problem" in " ".join(first["steps"])
    assert "No feedback" in core.fixing.repair_history(e.id)["statistics"][0]
    await core.fixing.record_outcome(e.id, True, attempt=first["attempt"])
    history = core.fixing.repair_history(e.id)
    assert "1/1" in history["statistics"][0] and "Verified by player" in reports.history_text(history["recent"])
    second = await core.fixing.fix_my_game(e.id, "black_screen", test=False)
    assert second["status"] == "nothing"
    with pytest.raises(SourceError):
        await core.fixing.record_outcome(e.id, False, attempt=first["attempt"])
    assert core.fixing.fix_stats()["rate"] == 100
    assert "2 attempts" in core.fixing.repair_history(e.id)["statistics"][0]


def test_only_confirmed_feedback_counts_in_percentages():
    from ezgd.library.repair_reports import statistics
    rows = [{"status": "fixed", "automatic": True}, {"status": "cancelled"}, {"status": "fixed", "player": True},
            {"status": "not_fixed"}, {"status": "fixed", "player": False}]
    line, = statistics(rows)
    assert "1/2" in line and "50%" in line and "4 attempts" in line and "1 unresolved" in line


async def test_backup_failure_prevents_install(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    calls = []

    def failed(entry):
        raise OSError("No space left")

    monkeypatch.setattr(core.fixing, "_protect_saves", failed)
    monkeypatch.setattr(core.library, "run_winetricks", lambda *a, **k: calls.append(a))
    with pytest.raises(OSError):
        await core.fixing.apply_trial(e.id, {"winetricks": ["vcrun2022"]})
    assert not calls and not core.play._followups()


async def test_late_crash_does_not_win_a_followup(core, tmp_path, monkeypatch):
    from ezgd.library import crashes
    e, _ = install(core, tmp_path, {})
    core.play._expect_followup(e.id, "a change")
    pending = core.play._followups()[str(e.id)]
    monkeypatch.setattr(crashes, "capture", lambda *args, **kwargs: {"code": 0, "kind": "crash", "played": 150})
    await core.play._after_play(e.id, 0, 150, follow=pending)
    assert core.fixing.fix_stats()["rate"] == 0


def test_report_dialog_preview_matches_saved_text(qtbot, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QDialog, QPlainTextEdit, QPushButton
    from ezgd.ui.dialogs import controllers, diagnose
    monkeypatch.setattr(controllers, "download_folder", lambda: tmp_path)

    def inspect(dialog):
        preview = dialog.findChild(QPlainTextEdit)
        assert preview.isReadOnly()
        for name in ("Copy report", "Save report"):
            next(b for b in dialog.findChildren(QPushButton) if b.text() == name).click()
        assert QApplication.clipboard().text() == next(tmp_path.glob("*.txt")).read_text() == preview.toPlainText()
        dialog.close()

    monkeypatch.setattr(QDialog, "exec", inspect)
    parent = QDialog()
    qtbot.addWidget(parent)
    parent._verdict = {"share": "Tested twice"}
    parent._diagnosis = {}
    parent._runs = []
    diagnose.DiagnoseDialog._share(parent)


async def test_undo_preserves_a_newer_launch_setting(core, tmp_path):
    e, _ = install(core, tmp_path, {})
    before = repairs.launch_settings(e)
    core.library.update(e.id, launch_args="-dx11")
    before["after"] = repairs.launch_settings(core.library.get(e.id))
    core.library.update(e.id, launch_args="-dx12")
    assert "launch args" in await core.fixing.undo_fix_my_game(e.id, before)
    assert core.library.get(e.id).launch_args == "-dx12"


async def test_skip_noop_and_isolate_cancellation(core, tmp_path, monkeypatch):
    import asyncio
    from ezgd.sources.base import SourceError
    e, _ = install(core, tmp_path, {})
    core.library.update(e.id, launch_args="-dx11")
    cands = [dict(label="DX11", overrides={"launch_args": "-dx11"})]
    monkeypatch.setattr(core.library, "run_trial", lambda *a: pytest.fail("unchanged setting was tested"))
    async with core.fixing._testing(e.id):
        assert not await core.fixing._run_candidates(e.id, cands, stop_on_success=True)
        with pytest.raises(SourceError):
            await asyncio.create_task(core.fixing.investigate(e.id))
        await core.fixing.cancel_trials()
        assert core.fixing._trial_cancel.is_set()
    async with core.fixing._testing(e.id):
        assert not core.fixing._trial_cancel.is_set()


def test_config_transaction_rolls_back_on_failure(tmp_path):
    from ezgd.library import fixgen
    first, second = tmp_path / "one.ini", tmp_path / "two.ini"
    first.write_text("x=0")
    bad = {"path": str(second), "kind": "ini", "create": True, "value": 2}
    with pytest.raises(KeyError):
        fixgen.backup_and_apply([{"path": str(first), "kind": "keyval", "key": "x", "value": 1}, bad])
    assert first.read_text() == "x=0" and not second.exists()


async def test_prefix_damage_and_copy_failure_are_distinct(core, tmp_path, monkeypatch):
    from ezgd.library import diagnose
    from ezgd.library.manager import LibraryError
    e, _ = install(core, tmp_path, {})
    prefix = tmp_path / "prefix"
    (prefix / "pfx" / "drive_c" / "windows").mkdir(parents=True)
    d = diagnose.diagnose(e, prefix, tmp_path / "log", protons=[], proton_name="")
    assert any(f.key == "prefix-incomplete" for f in d.findings)

    def failed_copy(*args):
        raise LibraryError("Could not copy the Proton prefix.")

    monkeypatch.setattr(core.library, "_trial_prefix", failed_copy)
    run = core.library.run_trial(e.id, dict(label="Current", overrides={}), 1)
    assert run["outcome"] == "error" and not run["comparable"]


async def test_learning_counts_failures_and_does_not_trigger_an_install(core, tmp_path):
    e, _ = install(core, tmp_path, {})
    key = "winetricks:vcrun2022"
    core.play._outcomes_path().write_text(json.dumps([
        {"game": g, "worked": g == "A", "keys": [key]} for g in ("A", "B", "C")]))
    finding = {"title": "Runtime", "confidence": 0.69, "fix": {"kind": "winetricks", "value": "vcrun2022"}}
    core.play._apply_learning(e, [finding])
    assert finding["confidence"] < 0.69 and "2 failures" in finding["learned"]
    core.play._outcomes_path().write_text(json.dumps([
        {"game": g, "worked": True, "keys": [key]} for g in ("A", "B", "C")]))
    finding["confidence"] = 0.69
    core.play._apply_learning(e, [finding])
    assert finding["confidence"] > 0.7
    applied = []
    await core.fixing._auto_repair(e.id, [finding], applied, lambda *a: pytest.fail("triggered an install"), "testing")
    assert not applied
