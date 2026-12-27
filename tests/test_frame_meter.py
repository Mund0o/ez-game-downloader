"""The frame meter: every test run logs its frames with an invisible MangoHud, because a screenshot can be black while
the game draws (Ghost Recon Wildlands' hidden window always captured black — and Fix my game once chose the wrong
Proton on such a picture). Frames counted beat a black picture; frames that stop while the game still runs are a
freeze; a Vulkan game that presented nothing drew nothing; MangoHud crashing in a game is never blamed on the setup."""

import os
import shutil
import time
from pathlib import Path

import pytest

from ezgd.library import manager as manager_mod
from ezgd.library import probes
from ezgd.library.manager import _with_meter

from test_release_fixes import core  # noqa: F401 — the shared AppCore fixture

FIXTURES = Path(__file__).parent / "fixtures" / "mangohud"


def test_a_real_mangohud_log_is_read_as_a_timeline(tmp_path):
    """(Recorded from vkcube with MangoHud 0.8.4: one row per frame, ``elapsed`` in nanoseconds since the log started
    — every 8th row kept.)"""
    shutil.copy(FIXTURES / "vkcube_2026-10-27_17-51-28.csv", tmp_path)
    began = time.mktime(time.strptime("2026-10-27_17-51-28", "%Y-%m-%d_%H-%M-%S"))
    m = probes.read_frames(tmp_path, began - 10)          # the run started 10 s before the log
    assert m["frames"] == 45 and m["process"] == "vkcube"
    assert 10 <= m["first"] < 10.1 and 12.9 < m["last"] < 13.1 and m["gap"] <= 0.1
    # the log of another process with fewer frames (a launcher) is not the game's
    (tmp_path / "launcher_2026-10-27_17-51-28.csv").write_text("fps,frametime,elapsed\n60,16.6,1000\n")
    assert probes.read_frames(tmp_path, began - 10)["process"] == "vkcube"
    assert probes.read_frames(tmp_path / "none", began) is None


def test_what_the_frames_say():
    drew = {"frames": 400, "first": 6.0, "last": 44.0, "gap": 0.2}
    assert probes.frame_verdict(drew, 45, True, True) == {"drawing": True, "stalled": 0,
                                                          "text": "it drew 400 frames (from 6 s on, MangoHud)"}
    stopped = probes.frame_verdict({**drew, "last": 20.0}, 45, True, True)
    assert stopped["drawing"] and stopped["stalled"] == 25 and "then none for the last 25 s" in stopped["text"]
    assert probes.frame_verdict({**drew, "last": 20.0}, 45, False, True)["stalled"] == 0     # it crashed: no freeze
    none = {"frames": 2, "first": 30.0, "last": 30.1, "gap": 0}
    assert probes.frame_verdict(none, 45, True, True)["drawing"] is False
    assert probes.frame_verdict(none, 45, True, False)["drawing"] is None    # OpenGL / WineD3D: MangoHud is blind
    assert probes.frame_verdict(None, 45, True, True)["drawing"] is None     # no log: says nothing


def test_frames_correct_the_picture():
    drawing = probes.frame_verdict({"frames": 400, "first": 6.0, "last": 44.0, "gap": 0}, 45, True, True)
    shown, why, frames = _with_meter(drawing, "black", "its picture stayed black (3 looks)", False)
    assert shown == "unknown" and frames is True and why.startswith("its window was captured black, but it drew")
    assert _with_meter(drawing, "menu", "it showed its menu", True)[0] == "menu"
    frozen = probes.frame_verdict({"frames": 400, "first": 6.0, "last": 12.0, "gap": 0}, 45, True, True)
    assert _with_meter(frozen, "unknown", "", None)[0] == "frozen"
    black = probes.frame_verdict({"frames": 0, "first": None, "last": None, "gap": 0}, 45, True, True)
    assert _with_meter(black, "unknown", "", None)[2] is False
    assert _with_meter(black, "unknown", "", True)[2] is True     # DXVK saw a swap chain present: that stands


def test_an_unchanged_picture_of_a_game_that_answers_is_not_a_freeze():
    still = "its picture did not change between 35s and 40s"
    drawing = probes.frame_verdict({"frames": 400, "first": 6.0, "last": 44.0, "gap": 3}, 45, True, True)
    assert _with_meter(drawing, "frozen", still, None, True)[0] == "unknown"
    assert _with_meter(drawing, "frozen", still, None, False)[:2] == ("frozen", still)     # one picture on and on
    stopped = probes.frame_verdict({"frames": 400, "first": 6.0, "last": 20.0, "gap": 3}, 45, True, True)
    assert _with_meter(stopped, "frozen", still, None, True)[0] == "frozen"
    for shown in ("error", "loading"):                                 # what it says on its screen stands
        assert _with_meter(drawing, shown, "", None, True)[0] == shown


@pytest.mark.parametrize("kind,alive", [("answers", True), ("draws on", True), ("hangs", False),
                                        ("hangs later", False), ("one picture", False), ("long load", False)])
def test_only_a_quiet_game_is_asked_and_only_a_prompt_answer_counts(tmp_path, monkeypatch, kind, alive):
    from ezgd.platform import repaint
    f = tmp_path / "Game.csv"
    f.write_text("intro\n")
    asked, until = [], [0.0]

    def draw():
        with open(f, "a") as fh:
            fh.write("frame\n")

    class Painter:
        def ask(self, pids):
            asked.append(time.monotonic())
            if kind == "answers" or (kind == "hangs later" and len(asked) == 1):
                draw()
            if kind == "draws on":                                     # one request, and it draws to the end
                until[0] = time.monotonic() + 60
            return len(pids)

        def close(self):
            pass
    monkeypatch.setattr(repaint, "Repainter", Painter)
    w = repaint.QuietWatch(tmp_path, 0.5, 0.8, 0.8, 60)
    w.pids = {1}
    began = time.monotonic()
    while time.monotonic() - began < 5:
        t = time.monotonic() - began
        if kind == "one picture" or time.monotonic() < until[0] or (kind == "long load" and t > 3.3):
            draw()
        time.sleep(0.05)
    w.close()
    assert w.alive is alive, (w.answers, asked)
    assert {"one picture": not asked, "draws on": len(asked) == 1}.get(kind, len(asked) >= 2), asked


def test_quit_game_next_to_settings_is_a_menu():
    from ezgd.library.picture import menu_visible
    assert menu_visible("Open the device Settings Feedback & contact [? More Games Ouit game")     # "IT THINKS!", as read
    assert menu_visible("Options Exit the game")
    assert not menu_visible("Could not connect. Retry Quit game")
    assert not menu_visible("You can turn sharing off at any time in Settings. Share Don't share")


GAME = """#!/bin/sh
# a test "game": presents FRAMES frames over its first 2 seconds (MangoHud's log, where the frame meter's config says),
# says it loaded DXGI like a Wine log would, then runs on
out=$(sed -n 's/^output_folder=//p' "$MANGOHUD_CONFIGFILE")
echo "MANGOHUD=$MANGOHUD" >> "{seen}"
echo '0134:trace:loaddll:build_module Loaded L"C:\\\\\\\\windows\\\\\\\\system32\\\\\\\\dxgi.dll" at 1: native'
if [ -n "$out" ]; then
  f="$out/game_$(date +%Y-%m-%d_%H-%M-%S).csv"
  {{ echo "os,cpu,gpu"; echo "Linux,cpu,gpu"; echo "fps,frametime,elapsed"; }} > "$f"
  i=0
  while [ $i -lt {frames} ]; do echo "100,10,$((i * 10000000))" >> "$f"; i=$((i + 1)); done
fi
sleep 60
"""


def game(core, tmp_path, frames: int):  # noqa: F811
    folder = tmp_path / "games" / "F"
    folder.mkdir(parents=True, exist_ok=True)
    seen = tmp_path / "seen.txt"
    script = folder / "run.sh"
    script.write_text(GAME.format(frames=frames, seen=seen))
    script.chmod(0o755)
    e = core.library.import_folder("F", folder)
    core.library.set_executable(e.id, script)
    return e, seen


def with_mangohud(monkeypatch):
    real = shutil.which
    monkeypatch.setattr(manager_mod.shutil, "which", lambda t, *a, **k: "/usr/bin/mangohud" if t == "mangohud"
                        else real(t, *a, **k))


def test_every_test_counts_its_frames(core, tmp_path, monkeypatch):  # noqa: F811
    with_mangohud(monkeypatch)
    e, _seen = game(core, tmp_path, 200)
    monkeypatch.setattr(core.library, "TRIAL_SECONDS", 6)
    monkeypatch.setattr(core.library, "SCREEN_LOOKS", ())
    r = core.library.run_trial(e.id, {"label": "t", "overrides": {}}, 1)
    assert r["outcome"] == "ran" and r["frames"] is True and r["meter"]["frames"] == 200, r
    assert "it drew 200 frames" in r["detail"] and "drawing frames" in r["progress"]
    assert not list((core.paths.data / "measure").glob("frames-*/*.csv"))           # the logs are not kept
    # frames that stop while it runs: frozen
    monkeypatch.setattr(probes, "STALL_SECONDS", 3)
    r = core.library.run_trial(e.id, {"label": "t", "overrides": {}}, 2)
    assert r["picture"] == "frozen" and r["stuck"] and "then none for the last" in r["detail"], r


def test_a_vulkan_game_that_presents_nothing_drew_nothing(core, tmp_path, monkeypatch):  # noqa: F811
    with_mangohud(monkeypatch)
    e, _seen = game(core, tmp_path, 0)
    monkeypatch.setattr(core.library, "TRIAL_SECONDS", 4)
    monkeypatch.setattr(core.library, "SCREEN_LOOKS", ())
    r = core.library.run_trial(e.id, {"label": "t", "overrides": {}}, 1)
    assert r["outcome"] == "ran" and r["frames"] is False and r["stuck"], r


def test_mangohud_crashing_is_never_blamed_on_the_setup(core, tmp_path, monkeypatch):  # noqa: F811
    from ezgd.library import syslog
    with_mangohud(monkeypatch)
    e, seen = game(core, tmp_path, 200)
    (Path(core.library.get(e.id).executable)).write_text("#!/bin/sh\necho \"MANGOHUD=$MANGOHUD\" >> " + str(seen)
                                                         + "\nexit 139\n")
    monkeypatch.setattr(core.library, "TRIAL_SECONDS", 4)
    monkeypatch.setattr(core.library, "SCREEN_LOOKS", ())
    calls = []

    def system_log(entry_id, since, pids, exe=None):
        calls.append(1)
        if len(calls) == 1:                                   # the first run: a segfault inside MangoHud
            ev = syslog.Event("segfault", "run.sh", 1, time.time(), detail="segfault at 0", lib="libMangoHud.so")
            return [ev], ""
        return [], ""
    monkeypatch.setattr(core.library, "_system_log", system_log)
    r = core.library.run_trial(e.id, {"label": "t", "overrides": {}}, 1)
    assert seen.read_text().split() == ["MANGOHUD=1", "MANGOHUD="]          # tested again, without MangoHud
    assert "meter_crash" not in r and e.id in core.library._no_meter


@pytest.mark.parametrize("hours", [0, 5, -9, 5.75])
def test_a_container_in_another_time_zone_does_not_hide_a_freeze(tmp_path, hours):
    """Steam's container names MangoHud's log in UTC when it does not know the computer's zone ("US/Eastern",
    2026-12-25): the first frame came "18017 s" into the test, and a game that froze in it was "still drawing"."""
    start = time.mktime(time.strptime("2026-12-25 05:58:40", "%Y-%m-%d %H:%M:%S"))
    name = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(start + 4 + hours * 3600))
    f = tmp_path / f"Game_{name}.csv"
    f.write_text("fps,frametime,elapsed\n" + "".join(f"60,16.6,{k * 100_000_000}\n" for k in range(1, 101)))   # 10 s
    os.utime(f, (start + 14, start + 14))
    m = probes.read_frames(tmp_path, start)
    assert m["first"] == 4.1 and m["last"] == 14.0
    v = probes.frame_verdict(m, 45, True, True)
    assert v["stalled"] == 31 and "frozen" in v["text"]


@pytest.mark.parametrize("alive", [True, False])
def test_a_game_that_draws_only_when_something_changes_is_not_frozen(core, tmp_path, monkeypatch, alive):  # noqa: F811
    """"IT THINKS!" (Bevy) draws nothing at its quiet menu until something moves: every test called it frozen. Its
    window is asked to paint now and then — a living game draws, a hanging one does not."""
    with_mangohud(monkeypatch)
    e, _seen = game(core, tmp_path, 200)
    monkeypatch.setattr(core.library, "TRIAL_SECONDS", 10)
    monkeypatch.setattr(core.library, "SCREEN_LOOKS", ())
    monkeypatch.setattr(core.library, "REPAINT_FROM", 2)
    monkeypatch.setattr(core.library, "REPAINT_EVERY", 1)
    monkeypatch.setattr(core.library, "REPAINT_QUIET", 1)
    monkeypatch.setattr(probes, "STALL_SECONDS", 4)
    asked, closed, start = [], [], time.time()

    class Painter:
        def ask(self, pids):
            asked.append(set(pids))
            for f in (core.paths.data / "measure").glob("frames-*/*.csv") if alive else ():
                with open(f, "a") as fh:
                    fh.write(f"60,16,{int((time.time() - start) * 1e9)}\n")
            return len(pids)

        def close(self):
            closed.append(1)
    monkeypatch.setattr(manager_mod.repaint, "Repainter", Painter)
    r = core.library.run_trial(e.id, {"label": "t", "overrides": {}}, 1)
    assert len(asked) >= 3 and all(asked) and closed == [1]          # only ever the test's own processes
    assert (r["picture"] != "frozen" and not r["stuck"]) if alive else (r["picture"] == "frozen" and r["stuck"]), r


@pytest.mark.parametrize("alive", [True, False])
def test_a_quiet_menu_in_a_hidden_test_is_not_frozen(core, tmp_path, monkeypatch, alive):  # noqa: F811
    """0.6.29 asked the game to paint, but a hidden test also compares pictures: a still menu stayed "frozen"."""
    from PySide6.QtGui import QImage, qRgb
    with_mangohud(monkeypatch)
    e, _seen = game(core, tmp_path, 200)
    monkeypatch.setattr(core.library, "TRIAL_SECONDS", 14)
    monkeypatch.setattr(core.library, "SCREEN_LOOKS", (4, 8, 11))
    monkeypatch.setattr(core.library, "REPAINT_FROM", 2)
    monkeypatch.setattr(core.library, "REPAINT_EVERY", 2)
    monkeypatch.setattr(core.library, "REPAINT_QUIET", 1)
    monkeypatch.setattr(probes, "STALL_SECONDS", 8)
    start, looked = time.time(), []

    class Painter:
        def ask(self, pids):
            for f in (core.paths.data / "measure").glob("frames-*/*.csv") if alive else ():
                with open(f, "a") as fh:
                    fh.write(f"60,16,{int((time.time() - start) * 1e9)}\n")
            return len(pids)

        def close(self):
            pass

    class Hidden:
        def __init__(self, names=None):
            pass

        def start(self):
            return True

        def check(self, ours):
            return [{"pid": 1, "id": "w", "class": "steam_app_1", "away": True}]

        def mute(self, pids):
            pass

        stop = close = lambda self: None

    def capture(window_id):
        looked.append(window_id)
        img = QImage(320, 180, QImage.Format.Format_RGB32)
        for y in range(180):
            for x in range(320):
                img.setPixel(x, y, qRgb(x % 256, y, 90))
        return img
    monkeypatch.setattr(manager_mod.repaint, "Repainter", Painter)
    monkeypatch.setattr(manager_mod.hidden_mod, "available", lambda: True)
    monkeypatch.setattr(manager_mod.hidden_mod, "HiddenSession", Hidden)
    monkeypatch.setattr(manager_mod.hidden_mod, "capture", capture)
    r = core.library.run_trial(e.id, {"label": "t", "overrides": {}}, 1, hidden=True)
    assert len(looked) == 3, r
    from ezgd.library import repairs
    assert repairs.passed(r) is alive and (r["picture"] == "frozen") is not alive, r


def test_without_a_display_nobody_is_asked(monkeypatch):
    from ezgd.platform.repaint import Repainter
    for display in (None, ":987"):                                   # none, or one that is not there
        monkeypatch.delenv("DISPLAY", raising=False)
        if display:
            monkeypatch.setenv("DISPLAY", display)
        p = Repainter()
        assert p.windows({1}) == [] and p.ask({1}) == 0
        p.close()

