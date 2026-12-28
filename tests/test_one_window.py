"""The site opens inside the game's window: no second window, and the way back to the sites is always there."""
import io
import zipfile

import pytest

from ezgd.catalog.models import DownloadMethod, Game, GameGroup
from ezgd.ui import gpu
from tests.test_ui import ui  # noqa: F401


@pytest.fixture
def opened(ui, qtbot, server):  # noqa: F811
    from ezgd.ui.dialogs import browser
    from ezgd.ui.dialogs.game_details import GameDetailsDialog
    if not browser.AVAILABLE:
        pytest.skip("Qt WebEngine not installed")
    win, core, _ = ui
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Game/Game.exe", b"MZ" + b"\0" * 100)
    server.add("/file/One.zip", data=buf.getvalue(), content_type="application/zip", chunk_delay=0.05,
               headers={"Content-Disposition": 'attachment; filename="One.zip"'})
    server.add("/d/one", data=b'<html><body><a id="dl" href="/file/One.zip">Download</a></body></html>',
               content_type="text/html")
    games = [Game(s, "950", "One Window", f"https://{s}.example/one/",
                  download_methods=[DownloadMethod("Host", server.url("/d/one"), "browser")])
             for s in ("steamrip", "ankergames")]
    for g in games:
        core.games.save(g)
    win.show()
    page = GameDetailsDialog(win.actions, GameGroup(games[0].dedup_key, games), win)
    qtbot.addWidget(page)
    page.show()

    def go():
        return browser.open_browser_download(win.actions, games[0], server.url("/d/one"), "Host", page)
    return page, go, games


def test_the_site_is_a_part_of_the_games_window(opened, qtbot):
    page, go, _ = opened
    web = go()
    assert not web.isWindow() and web.window() is page and page.pages.currentWidget() is web and web.isVisible()
    assert not page.back_btn.isHidden() and page.back_btn.text() == "Pick another site"
    page.back_btn.click()
    assert page.isVisible() and page.pages.currentWidget() is page.scroll and page.back_btn.isHidden()
    assert web.disposed
    assert go() is not web and page.web is not None                       # and in again


def test_a_sites_button_leaves_the_browser_for_that_sites_links(opened, qtbot):
    page, go, games = opened
    go()
    page.tab_group.buttons()[1].click()
    assert page.web is None and page.current.id == games[1].id


def test_minimising_does_not_close_the_site(opened, qtbot):
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtGui import QHideEvent
    page, go, _ = opened
    web = go()
    web.went_away.emit()                     # what a minimised window's parts send: gone from sight, not hidden
    QCoreApplication.sendEvent(web, QHideEvent())
    qtbot.wait(100)
    assert page.web is web and page.pages.currentWidget() is web


def test_closing_the_window_closes_the_site(opened, qtbot):
    page, go, _ = opened
    web = go()
    page.reject()
    assert web.disposed and not page.isVisible()


def test_the_window_goes_once_the_download_has_started_and_the_download_goes_on(opened, qtbot):
    page, go, _ = opened
    web = go()
    web.view.loadFinished.connect(lambda *_: web.page.runJavaScript("document.getElementById('dl').click();"))
    qtbot.waitUntil(lambda: not page.isVisible(), timeout=20000)
    assert web.started
    qtbot.waitUntil(lambda: web.started[0].state not in ("downloading", "paused"), timeout=20000)
    assert web.started[0].state not in ("failed", "cancelled")


@pytest.mark.parametrize("before,after", [("--disable-web-security", None), ("--foo --disable-web-security", "--foo"),
                                          ("--foo", "--foo"), (None, None)])
def test_a_switch_that_turns_site_security_off_is_not_taken_over(before, after):
    env = {} if before is None else {"QTWEBENGINE_CHROMIUM_FLAGS": before}
    assert gpu.drop_unsafe_flag(env) is (before != after)
    assert env.get("QTWEBENGINE_CHROMIUM_FLAGS") == after


def _database(folder, on: bool):
    import json
    import sqlite3
    db = folder / "ezgd.sqlite3"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        c.execute("INSERT OR REPLACE INTO settings VALUES ('browser_gpu', ?)", (json.dumps(on),))
    return db


def test_websites_are_drawn_by_the_graphics_card_only_when_asked(tmp_path, monkeypatch):
    monkeypatch.setattr(gpu.sys, "platform", "linux")
    monkeypatch.setattr(gpu, "_browser_marker", None)
    env = {}
    assert gpu.start_browser(tmp_path, tmp_path / "none", env) == "off" and env["QT_QUICK_BACKEND"] == "software"
    assert gpu.start_browser(tmp_path, _database(tmp_path, False), env) == "off"
    gpu.browser_opened()
    assert not (tmp_path / gpu.BROWSER_MARKER).exists()
    env["QTWEBENGINE_CHROMIUM_FLAGS"] += " --foo"                 # (restarted by the app: all of that is inherited)
    db = _database(tmp_path, True)
    assert gpu.start_browser(tmp_path, db, env) == "on" and env == {"QTWEBENGINE_CHROMIUM_FLAGS": "--foo"}
    assert not (tmp_path / gpu.BROWSER_MARKER).exists()           # no website opened: a crash is not its fault
    gpu.browser_opened()
    gpu.browser_ended()                                           # ended well: on again
    assert gpu.start_browser(tmp_path, db, {}) == "on"
    gpu.browser_opened()                                          # … and then the app was gone
    env = {}
    assert gpu.start_browser(tmp_path, db, env) == "skipped" and "--disable-gpu" in env["QTWEBENGINE_CHROMIUM_FLAGS"]
    assert gpu.start_browser(tmp_path, db, {}) == "on"            # tried again after that
    monkeypatch.setattr(gpu, "_browser_marker", None)
