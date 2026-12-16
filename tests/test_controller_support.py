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
