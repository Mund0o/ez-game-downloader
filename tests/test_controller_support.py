from ezgd.library import controller_log
from test_steam_controller_games import steam_pc  # noqa: F401
from test_release_fixes import core  # noqa: F401
from test_steaminput import ended, game, until


def test_timeline_is_bounded_and_rejects_free_text(tmp_path):
    events = controller_log.Timeline(tmp_path)
    for i in range(1200):
        events.record(1, "retry", layout=i, title="/home/tester", secret="abc", devices=["hidden"])
    with (tmp_path / "controller-1.jsonl").open("ab") as f:
        f.write(b'\xff\n[42, "unknown", {}]\n[42, "present", {"steam":"token"}]\n')
    rows = events.recent(1)
    assert len(rows) <= 128 and rows[-2][2] == {"layout": 1199} and not rows[-1][2]
    assert not events.recent(2)
    assert "hidden" not in str(rows) and "/home" not in str(rows)
    assert (tmp_path / "controller-1.previous").exists()


def test_trace_session_changes_and_exit(steam_pc, tmp_path):
    core, s = steam_pc
    lib = core.library
    s.valve = {0x1234}
    e = game(core, tmp_path, "Private title")
    s.add_shortcut(3555500035, e.title, entry_id=e.id)
    s.pads_for = {3555500035}
    lib.launch(e.id, confirmed=True)
    def events():
        return [event for _, event, _ in lib.controller_log.recent(e.id)]
    try:
        assert until(lambda: "present" in events())
        status = lib.controller_status(e.id)
        assert status["pads"] == 1 and status["own"] == 1 and status["running"]
        lib.recover_controller()
        s.pad_off = True
        lib.recover_controller()
        assert "lost" in events() and "waiting" in events()
        lib._pad_retry = (e.id, 0, 6)
        lib.recover_controller()
        assert "retry" in events()
    finally:
        ended(core, e.id)
    assert events()[0] == "direct" and events()[-1] == "exit"
    assert "Private title" not in str(lib.controller_status(e.id)["events"])


def test_report_uses_only_controller_data(steam_pc, tmp_path, monkeypatch):
    core, s = steam_pc
    e = game(core, tmp_path, "Secret Title")
    monkeypatch.delenv("EZGD_NO_GAMEPADS", raising=False)
    monkeypatch.setattr(controller_log.gamepads, "gamepad_info",
                        lambda: [("/home/tester/data", "Private gamepad name", 0x1234, 0x5678, 0)])
    (core.paths.logs / f"game-{e.id}.log").write_text("token=secret")
    s.log.write_text("do not share")
    core.library.controller_log.record(e.id, "retry", layout=123, steam_id="private")
    text = controller_log.report(core.library.controller_status(e.id))
    assert "1234:5678" in text and "Automatic reconnect requested" in text
    assert all(secret not in text.lower() for secret in ("private", "secret", "do not share", "/home", str(tmp_path)))
    p = controller_log.save_report(tmp_path, text)
    assert p.read_text() == text and p.stat().st_mode & 0o077 == 0
    assert p != controller_log.save_report(tmp_path, text)


def test_pad_is_ready_before_spawn_and_failure_releases_layout(steam_pc, tmp_path, monkeypatch):
    import pytest
    core, s = steam_pc
    lib = core.library
    e = game(core, tmp_path)
    s.valve = {0x1304}
    s.add_shortcut(3555500036, e.title, entry_id=e.id)
    s.pads_for = {3555500036}

    def spawn(*_):
        assert s.pads()
        assert lib.controller_log.recent(e.id)[-1][1] == "ready"
        raise OSError("spawn failed")

    monkeypatch.setattr(lib, "_spawn", spawn)
    with pytest.raises(OSError, match="spawn failed"):
        lib.launch(e.id, confirmed=True)
    assert not lib.input_layout.games and not lib.input_layout.watched
    assert until(lambda: s.sent[-1].endswith("/0"))


def test_steam_runner_waits_without_forcing_a_layout(steam_pc, tmp_path, monkeypatch):
    core, s = steam_pc
    lib = core.library
    e = game(core, tmp_path)
    s.valve = {0x1304}
    monkeypatch.setattr(lib, "_steam_made_pad", lambda: False)
    lib._prepare_controller(e, lib.launch_plan(e.id), via_steam=True, shortcut=3555500036)
    assert not s.sent and lib.controller_log.recent(e.id)[-1][1] == "timeout"


def test_steam_restart_and_device_return_interrupt_backoff(steam_pc, tmp_path, monkeypatch):
    import time
    from ezgd.platform import steam

    core, s = steam_pc
    lib = core.library
    e = game(core, tmp_path)
    s.valve = {0x1304}
    s.add_shortcut(3555500037, e.title, entry_id=e.id)
    s.pads_for = {3555500037}
    lib.launch(e.id, confirmed=True)
    try:
        assert until(lambda: any(row[1] == "present" for row in lib.controller_log.recent(e.id)))
        lib.recover_controller()
        s.active = 0
        monkeypatch.setattr(steam, "is_steam_running", lambda: False)
        lib._pad_retry = (e.id, 0, 45)
        lib.recover_controller()
        lib.recover_controller()
        assert len(s.sent) == 1 and e.id in lib._pad_offline
        monkeypatch.setattr(steam, "is_steam_running", lambda: True)
        lib.recover_controller()
        assert s.pads() and len(s.sent) == 2
        lib.recover_controller()
        s.active = 0
        s.valve.clear()
        lib.recover_controller()
        lib._pad_retry = (e.id, time.monotonic() + 45, 45)
        s.valve.add(0x1304)
        lib.recover_controller()
        assert s.pads() and len(s.sent) == 3
    finally:
        ended(core, e.id)


def test_late_valve_pad_can_use_same_fallback_as_at_startup(steam_pc, tmp_path):
    core, s = steam_pc
    lib = core.library
    e = game(core, tmp_path)
    s.add_shortcut(3555500038, "Other Game", entry_id=999)
    s.pads_for = {3555500038}
    lib.launch(e.id, confirmed=True)
    try:
        s.valve.add(0x1304)
        lib.recover_controller()
        lib._pad_retry = (e.id, 0, 6)
        lib.recover_controller()
        assert s.pads()
        assert "fallback" in [event for _, event, _ in lib.controller_log.recent(e.id)]
    finally:
        ended(core, e.id)


def test_selected_third_party_layout_used_before_launch_and_on_retry(steam_pc, tmp_path):
    import pytest
    from ezgd.library.manager import LibraryError
    core, s = steam_pc
    lib = core.library
    e = game(core, tmp_path)
    s.add_shortcut(3555500039, "Secret shortcut", entry_id=999)
    s.pads_for = {3555500039}
    lib.organize(e.id, favorite=True)
    lib.set_controller_profile(e.id, "steam", 3555500039)
    assert lib.get(e.id).controller_layout == 3555500039
    assert "Secret shortcut" not in controller_log.report(lib.controller_status(e.id))
    lib.launch(e.id, confirmed=True)
    try:
        assert s.pads() and not s.valve and s.active == 3555500039
        with pytest.raises(LibraryError):
            lib.set_controller_profile(e.id, "native")
        s.active = 0
        lib.recover_controller()
        lib._pad_retry = (e.id, 0, 6)
        lib.recover_controller()
        assert s.pads()
    finally:
        ended(core, e.id)
    with pytest.raises(LibraryError):
        lib.set_controller_profile(e.id, "steam", 123)
    lib.set_controller_profile(e.id, "auto")
    assert lib.get(e.id).organize == {"favorite": True}


def test_native_profile_never_forces_layout(steam_pc, tmp_path):
    import pytest
    from ezgd.library.manager import LibraryError
    core, s = steam_pc
    lib = core.library
    e = game(core, tmp_path)
    s.valve = {0x1304}
    s.add_shortcut(3555500040, e.title, entry_id=e.id)
    lib.set_controller_profile(e.id, "native")
    lib.launch(e.id, confirmed=True)
    try:
        lib.recover_controller()
        assert not s.sent and not lib.input_layout.watched
        with pytest.raises(LibraryError, match="Native"):
            lib.reconnect_controller(e.id)
        assert lib.hold_input_layout(e.id) == 0
    finally:
        ended(core, e.id)
    lib._steam_input_layout(e.id, {"shortcut": 3555500040})
    assert not s.sent and not lib.input_layout.watched
