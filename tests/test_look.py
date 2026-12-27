"""The window's own pieces: the sidebar's download box, the order of downloads, turning off, Library boxes."""

import pytest
from PySide6.QtCore import Qt

from ezgd.downloads.models import DownloadKind, DownloadStatus, DownloadTask
from test_ui import ui                                           # noqa: F401


def _queue(win, core, tmp_path, n=3):
    page = win.pages["downloads"]
    for i in range(1, n + 1):
        t = DownloadTask(kind=DownloadKind.HTTP, title=f"Game {i}", uri="https://x.test/f", dest_dir=str(tmp_path),
                         status=DownloadStatus.PAUSED, total_bytes=1000, downloaded_bytes=100 * i)
        core.downloads.repo.insert(t) if hasattr(core.downloads.repo, "insert") else core.downloads.repo.add(t)
        core.downloads.tasks[t.id] = t
        page.upsert(t.snapshot())
    return page, list(page.rows)


def test_the_order_is_changed_with_the_arrow_keys_and_the_mouse(ui, qtbot, tmp_path):  # noqa: F811
    win, core, _ = ui
    win.navigate("downloads")
    page, ids = _queue(win, core, tmp_path)
    qtbot.waitUntil(lambda: page._movable() == ids, timeout=5000)
    qtbot.keyClick(page.rows[ids[0]].handle, Qt.Key_Down)
    want = [ids[1], ids[0], ids[2]]
    assert page._movable() == want
    qtbot.waitUntil(lambda: [i for i in core.downloads.order() if i in ids] == want, timeout=5000)
    qtbot.keyClick(page.rows[ids[1]].handle, Qt.Key_Up)                      # the first one stays the first
    assert page._movable() == want
    last, first = page.rows[ids[2]], page.rows[ids[1]]
    qtbot.wait(50)                                                           # (the rows take their new places)
    page.drag(last, first.mapToGlobal(first.rect().topLeft()))
    assert page._movable()[0] == ids[2] and [i for i in core.downloads.order() if i in ids] == want    # not moved yet
    page.drop(last)
    qtbot.waitUntil(lambda: core.downloads.order()[0] == ids[2], timeout=5000)


def test_the_box_in_the_sidebar(ui, qtbot, tmp_path):  # noqa: F811
    win, core, _ = ui
    box = win.sidebar.downloads
    box.show_download(None)
    assert box.name.full_text() == "No downloads" and box.bar.isHidden()
    page, ids = _queue(win, core, tmp_path, 1)
    qtbot.waitUntil(lambda: box.percent.text() == "10%", timeout=5000)
    assert box.name.full_text() == "Game 1" and box.pause_btn.text() == "Resume"
    box.reduce_motion = True
    box._open(True)                                                           # the mouse is on it
    assert box.more.isVisible() and box.box.height() == box.LARGE
    bottom = box.box.geometry().bottom()
    box._open(False)
    assert box.box.height() == box.SMALL and box.box.geometry().bottom() == bottom        # it grows upwards
    qtbot.mouseClick(box.box, Qt.LeftButton)
    assert win.stack.currentWidget() is page and page.rows[ids[0]].details_open()
    win.resize(1020, 640)
    qtbot.waitUntil(lambda: win.sidebar.narrow, timeout=5000)
    box._open(True)
    assert not box.more.isVisible() and "Game 1" in box.box.toolTip()


def test_turning_off_is_announced_on_every_page_and_can_be_stopped(ui, qtbot):  # noqa: F811
    win, core, _ = ui
    win.show()
    win.navigate("home")
    bar = win.countdown
    assert bar.isHidden()
    bar.show_state({"seconds": 42, "choice": "shutdown", "doing": "turns off"})
    assert bar.isVisible() and "42" in bar.text.text()
    win.bridge.run_sync(core.when_done.choose("shutdown"))
    bar.keep_on.emit()
    qtbot.waitUntil(lambda: core.when_done.state()["choice"] == "nothing", timeout=5000)
    bar.show_state({"seconds": None, "choice": "nothing", "doing": None})
    assert bar.isHidden()


@pytest.fixture
def game(ui, qtbot, tmp_path):  # noqa: F811
    win, core, _ = ui
    folder = tmp_path / "games" / "Noted"
    folder.mkdir(parents=True)
    (folder / "noted.exe").write_bytes(b"MZ")
    e = win.bridge.run_sync(core.library_call("import_folder", "Noted", str(folder)))
    win.bridge.run_sync(core.library_call("mark_installed", e.id, str(folder), str(folder / "noted.exe")))
    win.navigate("library")
    page = win.pages["library"]
    qtbot.waitUntil(lambda: page.list.count() == 1, timeout=5000)
    page.select(e.id)
    qtbot.waitUntil(lambda: page.current_id == e.id, timeout=5000)
    return win, core, page, e.id


def test_a_note_is_kept_and_typing_survives_a_refresh(game, qtbot):
    win, core, page, eid = game
    page._switch_detail_tab("overview")
    win.activateWindow()
    page.overview.note.setFocus()
    qtbot.keyClicks(page.overview.note, "Uses the old save")
    old = page.overview.note
    page._render(eid)                                             # e.g. an update check came back
    assert page.overview.note is not old and page.overview.note.toPlainText() == "Uses the old save"
    qtbot.waitUntil(lambda: core.library.get(eid).note == "Uses the old save", timeout=5000)
    win.bridge.run_sync(core.library_call("organize", eid, favorite=True))
    assert core.library.get(eid).note == "Uses the old save"      # the star leaves it alone


def test_a_fix_is_switched_right_in_the_overview(game, qtbot):
    from ezgd.ui.widgets.setting_rows import Switch
    win, core, page, eid = game
    items = win.bridge.run_sync(core.library_call("fixes_for", eid))
    key = next(i["key"] for i in items if i["available"] and not i["enabled"] and not i["group"]
               and i["key"] not in ("protonfixes", "runtime"))
    page._switch_fix(eid, key, True)

    def on():
        return {i["key"] for i in win.bridge.run_sync(core.library_call("fixes_for", eid)) if i["enabled"]}
    qtbot.waitUntil(lambda: key in on(), timeout=5000)
    title = next(i["title"] for i in items if i["key"] == key)
    qtbot.waitUntil(lambda: any(s.accessibleName() == title for s in page.overview.findChildren(Switch)), timeout=5000)
    before = on()
    next(s for s in page.overview.findChildren(Switch) if s.accessibleName() == title).click()
    qtbot.waitUntil(lambda: on() == before - {key}, timeout=5000)


def test_home_offers_the_games_played_last(ui, qtbot):  # noqa: F811
    from ezgd.library.models import LibraryEntry, LibraryStatus
    from ezgd.ui.widgets.jump_back import played_text
    win, *_ = ui
    home = win.pages["home"]
    games = [LibraryEntry(title=f"G{i}", id=i, status=LibraryStatus.INSTALLED, last_played_at=i * 100.0)
             for i in range(1, 9)]
    games[7].status = LibraryStatus.BROKEN
    games[6].organize = {"hidden": True}
    qtbot.waitUntil(lambda: win.pages["library"].summary.full_text() != "", timeout=5000)    # (its own list is in)
    qtbot.wait(50)
    home.set_library(games + [LibraryEntry(title="Never", id=50, status=LibraryStatus.INSTALLED)])
    assert [e.title for e in home.played.entries] == ["G6", "G5", "G4", "G3", "G2", "G1"]
    opened = []
    home.played.opened.connect(opened.append)
    _e, r = home.played._tiles()[1]
    qtbot.mouseClick(home.played, Qt.LeftButton, pos=r.center().toPoint())
    assert opened == [5] and win.stack.currentWidget() is win.pages["library"]
    assert (played_text(0), played_text(3700)) == ("Not played long", "1 h 1 min")


def test_sources_that_do_not_answer_are_named(ui):  # noqa: F811
    win, *_ = ui
    box = win.pages["home"].sources
    s = {"homepage": "https://x.test", "enabled": True, "description": "", "message": "timed out", "notes": []}
    box.show_sources([{**s, "id": "onlinefix", "name": "OnlineFix", "status": "ok"},
                      {**s, "id": "steamrip", "name": "SteamRIP", "status": "unavailable"},
                      {**s, "id": "fitgirl", "name": "FitGirl", "status": "ok", "enabled": False}])
    assert box.chip.text() == "1 of 2 online"
    rows = [box.list.itemAt(i).widget() for i in range(3)]
    assert [r.accessibleName().split(": ")[1] for r in rows] == ["Online", "Not answering", "Switched off"]
    assert "timed out" in rows[1].toolTip()
