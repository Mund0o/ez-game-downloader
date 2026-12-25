"""Offline regression replays for Diagnose. No physical controller or game installation required."""
from types import SimpleNamespace
import time

import pytest

from ezgd.library import diagnose, fixgen, gameplay, picture, probes, repair_reports, repair_state, repairs
from test_release_fixes import core, install  # noqa: F401


@pytest.mark.parametrize("text,code,expected", [
    ("Failed to load save file", 1, "save-load"),
    ("SaveGame data corrupt", 0, "save-load"),
    ("Invalid save version", 1, "save-load"),
    ("Failed to deserialize savegame", 1, "save-load"),
    ("LoadGameFromSlot", 1, "save-load-suspected"),
    ("Loading save file 1", -11, "save-load-suspected"),
    ("Loading save file 1", 0, None),
    ("LoadGameFromSlot", -15, None),
    ("New game", 1, None),
    ("Save file written successfully", 1, None),
])
def test_save_alerts(text, code, expected):
    findings = diagnose.r_loading(SimpleNamespace(everything=text, run=SimpleNamespace(exit_code=code)))
    assert (findings[0].key if findings else None) == expected


@pytest.mark.parametrize("text,entered", [
    ("Main menu", False), ("Loading scene", False), ("Loading save game", False),
    ("PRESS ANY BUTTON", False), ("Gameplay started", True), ("Savegame loaded", True),
    ("Entered gameplay", True), ("Player spawned", True), ("Match started", True),
    ("LogGameMode: State changed to InProgress", True),
])
def test_gameplay_signals(text, entered):
    watch = gameplay.Watch("test", "")
    watch.observe(text, 90)
    assert watch.start == (90 if entered else None)
    watch.entered(150, "player")
    assert watch.start == (90 if entered else 150)


@pytest.mark.parametrize("word", ["Loading", "Loading game", "Please wait", "Compiling shaders", "Loading world"])
def test_animated_loading_never_counts_as_menu(word):
    looks = [picture.Look(t, peak=255, grid=bytes([t]), text=[word]) for t in (8, 24, 40)]
    assert picture.judge(looks)[0] == "loading"
    assert not repairs.passed({"outcome": "ran", "picture": "loading"})
    looks.append(picture.Look(45, peak=255, grid=b"a", menu=True))
    assert picture.judge(looks)[0] == "menu"


@pytest.mark.parametrize("seconds,spikes,expected", [
    (30, 4, False), (15, 2, False), (45, 6, False), (30, 5, False), (60, 8, False),
    (60, 5, True), (90, 8, True), (120, 12, False), (30, 1, True), (60, 0, True),
])
def test_stutter_replays(seconds, spikes, expected):
    base = dict(seconds=60, spikes=8, fps=60, low1=40)
    assert probes.smoother(dict(base, seconds=seconds, spikes=spikes), base)[0] is expected


@pytest.mark.parametrize("issue", ["failed to join", "connection timed out", "connection refused",
                                   "join session failed", "matchmaking failed", "network failure"])
def test_online_join_failures(issue):
    watch = gameplay.Watch("test", "online")
    watch.observe(issue, 100)
    assert "join-failed" in watch.issues


@pytest.mark.parametrize("event,expected", [
    ("lost", "disconnected"), ("closed", "lost-handle"), ("reopened", "ok"),
    ("stale handle", "disconnected"), ("replacement", "lost-handle"),
])
def test_controller_loss_and_reconnect(event, expected, monkeypatch):
    pad = dict(name="Controller", physical="virtual:1", virtual=True)
    handle = dict(pad, node="event1", kind="event", pad=True)
    devices = [pad]
    opened = [handle]
    monkeypatch.setattr(probes, "connected_pads", lambda: devices.copy())
    monkeypatch.setattr(probes, "opened_inputs", lambda _: opened.copy())
    p = probes.Probe("controller")
    p.sample({1})
    assert p.result()["ok"]
    devices.clear()
    if event in ("closed", "replacement"):
        devices.append(dict(pad, physical="virtual:2") if event == "replacement" else pad)
    if event not in ("stale handle", "replacement"):
        opened.clear()
    p.sample({1})
    if event == "reopened":
        devices.append(pad)
        opened.append(handle)
        p.sample({1})
    assert p.result()["cause"] == expected
    assert p.pad_losses == 1


def test_few_replies_do_not_hide_unresolved_attempts():
    rows = [{"status": "fixed", "player": True}] + [{"status": "not_fixed"}] * 9
    line, = repair_reports.statistics(rows)
    assert "1/10 confirmed successes (10%)" in line and "9 unanswered" in line


def test_restore_clean_settings_only_inside_trial(tmp_path):
    folder = tmp_path / "prefix"
    trial = tmp_path / "test"
    folder.mkdir()
    trial.mkdir()
    src = folder / "GameUserSettings.ini"
    dst = trial / src.name
    src.write_bytes(b"original")
    dst.write_bytes(b"copy")
    edit = {"kind": "clean_ini", "path": str(src)}
    done = fixgen.apply_edits([edit], (folder, trial))
    assert dst.read_bytes() == b"" and src.read_bytes() == b"original"
    fixgen.revert_edits(done)
    assert dst.read_bytes() == b"copy"
    dst.unlink()
    dst.symlink_to(src)
    with pytest.raises(OSError):
        fixgen.apply_edits([edit], (folder, trial))
    assert src.read_bytes() == b"original"


async def test_persistent_undo(core, tmp_path):
    e, root = install(core, tmp_path, {"a.ini": b"new", "b.ini": b"player"})
    before = dict(repairs.launch_settings(e), at=1)
    core.library.update(e.id, launch_args="-windowed")
    entry = core.library.get(e.id)
    before["after"] = repairs.launch_settings(entry)
    repair_state.save_undo(core.fixing._state_file(e.id, "undo"), entry, before,
                           {root / name: (b"old", b"new") for name in ("a.ini", "b.ini")})
    core.fixing._config_undo.clear()
    msg = await core.fixing.undo_last_repair(e.id)
    assert "b.ini" in msg and (root / "b.ini").read_bytes() == b"player"
    assert (root / "a.ini").read_bytes() == b"old"
    assert not core.library.get(e.id).launch_args
    assert not core.fixing._state_file(e.id, "undo").exists()


async def test_twenty_minutes_after_entering_gameplay(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    repair_state.write(core.fixing._state_file(e.id, "watch"), dict(attempt="a", symptom="", at=time.time()))
    elapsed = 60
    monkeypatch.setattr(core.library, "running_ids", lambda: [e.id])
    monkeypatch.setattr(core.library, "is_suspended", lambda _: False)
    monkeypatch.setattr(core.library, "game_processes", lambda _: [])
    monkeypatch.setattr(core.library, "session_seconds", lambda _: elapsed)
    monkeypatch.setattr(gameplay, "session_log", lambda *a: "Main menu")
    await core.play._sample_play_checks()
    elapsed = 1500  # waiting at a menu for 24 minutes must not exhaust the gameplay window
    await core.play._sample_play_checks()
    assert core.play._play_checks[e.id].seconds == 0
    await core.play.mark_gameplay(e.id)
    elapsed += 1199
    await core.play._sample_play_checks()
    assert e.id in core.play._play_checks
    elapsed += 1
    await core.play._sample_play_checks()
    assert not core.play._play_checks
    assert repair_state.read(core.fixing._state_file(e.id, "played"))["seconds"] == 1200
    await core.play._sample_play_checks()
    assert not core.play._play_checks


@pytest.mark.parametrize("signal", ["", "Player spawned"])
def test_final_sample_checks_for_gameplay_before_falling_back(monkeypatch, signal):
    watch = gameplay.Watch("a", "")
    library = SimpleNamespace(game_processes=lambda _: [])
    entry = SimpleNamespace(id=1)
    monkeypatch.setattr(gameplay, "session_log", lambda *args: "")
    assert not watch.sample(library, entry, 5)
    monkeypatch.setattr(gameplay, "session_log", lambda *args: signal)
    assert watch.sample(library, entry, 1200) == (not signal)
    if signal:
        assert watch.seconds == 0 and watch.timer == "game"
        assert not watch.sample(library, entry, 2399)
        assert watch.sample(library, entry, 2400)
    else:
        assert watch.seconds == 1200 and watch.timer == "launch"


async def test_restart_validates_current_build(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    path = core.paths.data / "diagnosis" / "interrupted.json"
    saved = dict(entry=e.id, symptom="controller", mode="quick", at=time.time(),
                 context=repair_state.context(e, "controller"), failed=["tried"])
    repair_state.write(path, saved)
    calls = []

    async def resume(*args, **kwargs):
        calls.append(kwargs)
        return {"status": "seen"}

    monkeypatch.setattr(core.fixing, "fix_my_game", resume)
    await core.fixing._resume_diagnosis()
    assert calls == [dict(mode="quick", resume=saved)]
    core.library.update(e.id, launch_args="--changed")
    await core.fixing._resume_diagnosis()
    assert len(calls) == 1


async def test_quick_budget(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    trials = []

    async def diagnosis(*args, **kwargs):
        return {"summary": "", "findings": [], "suggest_diagnostic_run": False}

    def fail(eid, cand, n, cancel, **kwargs):
        trials.append(kwargs)
        return dict(cand, outcome="crashed", seconds=2, detail="synthetic crash")

    candidates = [dict(label=str(n), overrides={"launch_args": str(n)}) for n in range(10)]
    monkeypatch.setattr(core.fixing, "diagnose_game", diagnosis)
    monkeypatch.setattr(core.library, "trial_candidates", lambda *a, **kw: candidates)
    monkeypatch.setattr(core.library, "run_trial", fail)
    result = await core.fixing.fix_my_game(e.id, mode="quick")
    assert result["status"] == "not_fixed" and len(trials) == 4
    assert all(t["seconds"] == 30 for t in trials)
    assert not (core.paths.data / "diagnosis" / "interrupted.json").exists()


async def test_real_history_profile_and_feedback(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})

    async def diagnosis(*args, **kwargs):
        return {"summary": "", "findings": [], "suggest_diagnostic_run": False}

    def trial(eid, cand, n, cancel, **kwargs):
        ok = cand["overrides"].get("launch_args") == "-windowed"
        return dict(cand, outcome="ran" if ok else "crashed", picture="menu" if ok else None,
                    detail="replay", seconds=4, probe={"ok": ok, "cause": "ok" if ok else "lost-handle"})

    monkeypatch.setattr(core.fixing, "diagnose_game", diagnosis)
    monkeypatch.setattr(core.library, "run_trial", trial)
    monkeypatch.setattr(core.library, "trial_candidates", lambda *a, **kw: [
        {"label": "current", "overrides": {}}, {"label": "fix", "overrides": {"launch_args": "-windowed"}}])
    result = await core.fixing.fix_my_game(e.id, "controller")
    assert result["status"] == "trying"
    path = core.fixing._state_file(e.id, "profiles")
    assert not path.exists()
    await core.fixing.record_outcome(e.id, True, attempt=result["attempt"])
    assert "Player feedback · worked" in core.fixing.repair_history(e.id)["recent"][-1]["report"]
    core.library.update(e.id, launch_args="--new")
    monkeypatch.setattr(core.library, "trial_candidates", lambda *a, **kw: [{"label": "current", "overrides": {}}])
    trials = await core.fixing.run_trials(e.id, [], symptom="controller")
    assert trials[1]["overrides"]["launch_args"] == "-windowed"
    assert trials[1]["confirmed"]
    from pathlib import Path
    Path(e.executable).write_bytes(b"new build")
    trials = await core.fixing.run_trials(e.id, [], symptom="controller")
    assert len(trials) == 1


async def test_recent_failures_retry_last_then_reset(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    failed = {"launch_args": "-dx11"}
    other = {"launch_args": "-windowed"}
    order = []
    candidates = [{"label": str(i), "overrides": v} for i, v in enumerate(({}, failed, other))]

    async def fake(entry_id, symptom, test, background):
        order.extend(r["overrides"] for r in await core.fixing._run_candidates(entry_id, candidates, adaptive=False))
        return dict(status="not_fixed", kept=None, applied=[])

    monkeypatch.setattr(core.fixing, "_fix_my_game", fake)
    monkeypatch.setattr(core.library, "run_trial", lambda eid, cand, n, cancel:
                        dict(cand, outcome="crashed", seconds=1, detail="test"))
    repair_state.write(core.fixing._attempts_path(), [dict(id="last", entry=e.id, at=time.time(), status="not_fixed",
                       context=repair_state.context(e, ""), failed=[repair_state.digest(failed)])])
    await core.fixing.fix_my_game(e.id)
    assert order == [{}, other, failed]
    order.clear()
    await core.fixing.fix_my_game(e.id, "controller")
    assert order == [{}, failed, other]


def test_report_masks_device_details_and_logs():
    data = {"played": {"seconds": 1200, "issues": ["join-failed", "/home/private"], "connections": 2}}
    runs = [{"perf": {"fps": 60.1, "low1": 40.4, "gpu": "/home/private"},
             "probe": {"cause": "lost-handle", "facts": {"opened": ["/home/private"]}},
             "progress": ["graphics started", "/home/private"]}]
    text = repair_reports.share_text(data, {"mode": "deep"}, runs)
    assert "join-failed" in text and "lost-handle" in text and "fps=60.1" in text
    assert "private" not in text


def test_multiple_addons_are_independent(tmp_path):
    for name in ("DXGI.DLL", "DInput8.dll"):
        (tmp_path / name).touch()
    (tmp_path / "BepInEx").mkdir()
    fixes = fixgen._injected(SimpleNamespace(exe=tmp_path / "Game.exe"), [])
    assert {f.gen_id for f in fixes} == {"disable:dxgi.dll", "disable:dinput8.dll", "mods:doorstop"}
    assert all(len(f.dll_overrides) <= 1 for f in fixes)


async def test_driver_changes_do_not_promote_stale_outcomes(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    fx = dict(kind="enable_fix", value="vsync")
    item = dict(title="VSync", confidence=0.5, fix=fx)
    monkeypatch.setattr(repair_state, "hardware", lambda: {"gpus": [{"driver": "new"}]})
    repair_state.write(core.play._outcomes_path(), [{"game": "A", "keys": ["enable_fix:vsync"], "worked": True,
                                              "hardware": {"gpus": [{"driver": "old"}]}}])
    core.play._apply_learning(e, [item])
    assert item["confidence"] == 0.5
    monkeypatch.setattr(repair_state, "hardware", lambda: {"gpus": [{"driver": "old"}]})
    core.play._apply_learning(e, [item])
    assert item["confidence"] > 0.5
