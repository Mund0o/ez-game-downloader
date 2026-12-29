"""Settings really do something: every control saves, shows what is set, and what it promises happens at once.

2026-12-25, a check of all settings found some that did not: the mouse wheel changed values while scrolling, a press on
a number's arrow was only saved after clicking elsewhere, the network timeout waited for a restart, an emptied Games
folder was saved as "nowhere", another Steam folder kept the old Proton list, …"""

import os

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QLineEdit, QSlider, QSpinBox

from ezgd.core.settings import Settings, SettingsStore
from ezgd.platform import IS_LINUX, IS_WINDOWS
from ezgd.ui.pages.settings import NEEDS, PLACES
from test_ui import ui  # noqa: F401

# saved, but not on the desktop's Settings page
ELSEWHERE = {
    "sources_enabled", "theme_accent", "update_repo",              # there, as switches / colours / the repository box
    "brain_enabled",                                               # The Brain's own panel
    "couch_library_sort",                                          # couch mode's Library: Sort
    "proton_version", "cover_cache_mb",                            # config.toml only
    "couch_gpu",                                                   # no longer used
    "brain_code_repairs", "brain_research", "share_super_deep_outcomes",   # only while Super Deep is available
}


@pytest.fixture
def page(ui, qtbot):  # noqa: F811
    win, core, _ = ui
    win.navigate("settings")
    p = win.pages["settings"]
    p.win, p.core = win, core
    qtbot.waitUntil(lambda: p._shown.get("install_dir") == core.settings.get("install_dir"), timeout=5000)
    qtbot.wait(150)
    return p


def put(page, key, value):
    page.win.bridge.run_sync(page.core.set_setting(key, value))


def test_every_setting_has_a_control(page):
    missing = set(Settings.field_names()) - set(page.widgets) - ELSEWHERE
    if IS_WINDOWS:
        missing = set()
    assert not missing
    assert set(page.widgets) <= set(Settings.field_names()) and set(page.simple) <= set(page.widgets)


def _another(w, now):
    """Change a control the way a person does; the value it should save."""
    if isinstance(w, QCheckBox):
        QTest.mouseClick(w, Qt.LeftButton)
        return not now
    if isinstance(w, QSpinBox):
        w.stepUp() if w.value() < w.maximum() else w.stepDown()          # one press on its arrow, nothing else
        return w.value()
    if isinstance(w, QSlider):
        w.setValue(w.value() + 5)
        return w.value()
    if isinstance(w, QComboBox):
        w.setCurrentIndex((w.currentIndex() + 1) % w.count())
        return w.currentData()
    raise AssertionError(type(w))


def test_every_control_saves_and_shows_again(page, qtbot, monkeypatch, tmp_path):
    """Both pages: used like a person would, the setting is stored (also for the next start) and shown everywhere."""
    from ezgd.platform import autostart
    from ezgd.ui import couch_sounds
    monkeypatch.setattr(autostart, "apply", lambda on: True)
    monkeypatch.setattr(couch_sounds, "preview", lambda v: None)
    core = page.core
    texts = {"install_dir": str(tmp_path / "g2"), "download_dir": str(tmp_path / "d2"),
             "save_sync_dir": str(tmp_path / "sync"), "steam_root": str(tmp_path / "St"), "steam_web_api_key": "ABC",
             "unrar_tool": "/bin/sh" if os.name == "posix" else os.environ["COMSPEC"]}
    for name, controls in (("advanced", page.widgets), ("simple", page.simple)):
        for key, w in controls.items():
            if key == "own_overlay":                                 # asks first: test_friends_ui
                continue
            if key in NEEDS and key in page.rows:                    # (greyed out while the other one is off)
                other, _on = NEEDS[key]
                put(page, other, {"downloads_in_game_folder": False, "couch_window": "custom"}.get(other, True))
                qtbot.waitUntil(lambda k=key: page.rows[k].isEnabled(), timeout=5000)
            if name == "advanced":
                page.show_advanced(next((k for k, _t, _i in PLACES if _is_on(page, key, k)), "downloads"))
            else:
                page.show_simple()
            if isinstance(w, QLineEdit):
                want = texts[key] + ("-b" if name == "simple" else "")
                w.setText(want)
                w.editingFinished.emit()
            else:
                want = _another(w, core.settings.get(key))
            qtbot.waitUntil(lambda k=key, v=want: core.settings.get(k) == v, timeout=5000)
            assert SettingsStore(core.db).get(key) == want, key       # the next start reads it back
    qtbot.wait(300)
    for controls in (page.widgets, page.simple):                      # … and every control shows what is set
        for key, w in controls.items():
            v = core.settings.get(key)
            shown = w.isChecked() if isinstance(w, QCheckBox) else w.currentData() if isinstance(w, QComboBox) else \
                w.text() if isinstance(w, QLineEdit) else w.value()
            assert shown == v, key


def _is_on(page, key, place):
    title = dict((k, t) for k, t, _i in PLACES)[place]
    return key in page.rows and any(page.rows[key] in s.rows for s in page._sections if s.place == title)


def test_scrolling_the_page_never_changes_a_setting(page, qtbot):
    before = page.core.settings.as_dict()
    for controls in (page.widgets, page.simple):
        for w in list(controls.values()) + [page.speed, page.updates]:
            if isinstance(w, (QSpinBox, QComboBox, QSlider)):
                w.setFocus()
                for d in (-120, 120):
                    at = QPointF(5, 5)
                    QApplication.sendEvent(w, QWheelEvent(at, QPointF(w.mapToGlobal(QPoint(5, 5))), QPoint(),
                                                          QPoint(0, d), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase,
                                                          False))
    qtbot.wait(300)
    assert page.core.settings.as_dict() == before


def test_one_page_with_the_everyday_settings_first(page, qtbot):
    everyday = [s for s in page._first if s.isVisibleTo(page)]
    assert len(everyday) == 3 and len(page.simple) + 4 <= 12          # (short enough to take in at a glance)
    assert not any(s.isVisibleTo(page) for s in page._sections)       # every topic closed
    seen = []
    for key, title, _ic in PLACES:  # one topic at a time, in place, every setting in one
        page.nav_buttons[key].click()
        shown = [s for s in page._sections if s.isVisibleTo(page)]
        assert shown and {s.place for s in shown} == {title} and everyday[0].isVisibleTo(page)
        seen += [r for s in shown for r in s.rows if r.isVisibleTo(page)]
    assert set(seen) == {r for s in page._sections for r in s.rows} - page._twice     # nothing is on the page twice
    page.nav_buttons[PLACES[-1][0]].click()                           # a second click closes it
    assert page.place is None and not any(s.isVisibleTo(page) for s in page._sections)


def test_an_opened_topic_comes_into_view(page, qtbot):
    page.win.resize(1100, 700)
    page.show_advanced("couch")
    line = page.topics["couch"].line
    qtbot.waitUntil(lambda: 0 <= line.mapTo(page.view.viewport(), QPoint(0, 0)).y() < 200, timeout=3000)


def test_find_reaches_settings_from_the_short_page(page):
    for words, key in (("retries", "http_max_retries"), ("upnp", "torrent_enable_upnp"),
                       ("speed", "play_speed_limit_kbps"), ("18", "hide_adult_games"),
                       ("intro volume", "couch_intro_volume")):
        page.find.setText(words)
        assert page.rows[key].isVisibleTo(page), words
        assert not page.rows["max_concurrent_downloads"].isVisibleTo(page), words
        assert not page.rows["http_max_retries"].isVisibleTo(page) or key == "http_max_retries", words
        page.find.clear()
        assert page._first[0].isVisibleTo(page) and not page.rows[key].isVisibleTo(page)


def test_one_speed_limit_for_everything_on_the_short_page(page, qtbot):
    core = page.core
    page.speed.setCurrentIndex(page.speed.findData(5120))
    qtbot.waitUntil(lambda: core.settings.get("torrent_download_limit_kbps") == 5120, timeout=5000)
    assert core.settings.get("http_speed_limit_kbps") == 5120 and core.bucket.rate == 5120 * 1024
    put(page, "http_speed_limit_kbps", 700)                           # different ones, set on the Advanced page
    qtbot.waitUntil(lambda: page.speed.currentText().startswith("Different"), timeout=5000)
    assert core.settings.get("torrent_download_limit_kbps") == 5120   # (showing that changes nothing)
    put(page, "torrent_download_limit_kbps", 700)
    qtbot.waitUntil(lambda: page.speed.currentText() == "0.68 MB/s", timeout=5000)


def test_game_updates_in_one_choice(page, qtbot):
    core = page.core
    for how, check, auto in (("auto", True, True), ("off", False, False), ("tell", True, False)):
        page.updates.setCurrentIndex(page.updates.findData(how))
        qtbot.waitUntil(lambda c=check, a=auto: (core.settings.get("check_game_updates"),
                                                 core.settings.get("auto_update_games")) == (c, a), timeout=5000)
        qtbot.wait(150)
        assert page.updates.currentData() == how


def test_a_cleared_or_wrong_folder_is_never_saved(page, qtbot):
    core = page.core
    w = page.simple["install_dir"]
    w.setText("")
    w.editingFinished.emit()
    qtbot.waitUntil(lambda: core.settings.get("install_dir") == Settings().install_dir, timeout=5000)
    qtbot.waitUntil(lambda: w.text() == Settings().install_dir, timeout=5000)
    w.setText("just a name")
    w.editingFinished.emit()
    qtbot.waitUntil(lambda: w.text() == Settings().install_dir, timeout=5000)        # refused: shown as it is again
    assert core.settings.get("install_dir") == Settings().install_dir


def test_an_emptied_games_folder_from_an_older_version_is_mended(db):
    db.execute("INSERT INTO settings (key, value, updated_at) VALUES ('install_dir', '\"\"', 0)")
    assert SettingsStore(db).get("install_dir") == Settings().install_dir


@pytest.mark.skipif(os.name != "posix" or os.getuid() == 0, reason="folder permissions")
def test_a_folder_games_cannot_be_saved_in_is_said(page, qtbot, tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    put(page, "install_dir", str(locked / "games"))
    qtbot.waitUntil(lambda: "cannot be saved" in page.folder_info.text.text(), timeout=5000)
    put(page, "install_dir", str(tmp_path / "fine"))
    qtbot.waitUntil(lambda: "free" in page.folder_info.text.text(), timeout=5000)


def test_values_from_elsewhere_are_shown_as_they_are(page, qtbot):
    """Set in couch mode or by config.toml, and not one of the choices here: shown, and not changed by looking."""
    for key, value, text in (("download_from", "01:15", "01:15"), ("couch_resolution", "1366x768", "1366 × 768"),
                             ("couch_screen", "HDMI-A-9", "HDMI-A-9 (not connected)"),
                             ("couch_ui_scale", 130, "130 %")):
        put(page, key, value)
        qtbot.waitUntil(lambda k=key, t=text: page.widgets[k].currentText() == t, timeout=5000)
        assert page.core.settings.get(key) == value
    put(page, "http_speed_limit_kbps", 5_000_000)
    qtbot.wait(200)
    page.widgets["http_speed_limit_kbps"].editingFinished.emit()
    qtbot.wait(200)
    assert page.core.settings.get("http_speed_limit_kbps") == 5_000_000


def test_a_setting_that_needs_another_one_is_greyed_out(page, qtbot):
    states = {"downloads_in_game_folder": (False, True), "couch_window": ("custom", "fullscreen")}
    for key, (other, _on_) in NEEDS.items():
        if key not in page.rows:
            continue
        on, off = states.get(other, (True, False))
        put(page, other, off)
        qtbot.waitUntil(lambda k=key: not page.rows[k].isEnabled(), timeout=5000)
        put(page, other, on)
        qtbot.waitUntil(lambda k=key: page.rows[k].isEnabled(), timeout=5000)


def test_network_and_torrent_settings_apply_at_once(page):
    core = page.core
    put(page, "http_timeout_seconds", 77)
    assert core.client._client.timeout.read == 77 and core.client._client.timeout.connect == 15
    put(page, "http_max_retries", 2)
    assert core.http_engine.max_retries == 2
    put(page, "cache_ttl_minutes", 7)
    assert core.fetcher.default_ttl == 420
    for key, value, name, want in (("torrent_max_connections", 55, "connections_limit", 55),
                                   ("torrent_download_limit_kbps", 100, "download_rate_limit", 102400),
                                   ("torrent_upload_limit_kbps", 50, "upload_rate_limit", 51200),
                                   ("torrent_enable_dht", False, "enable_dht", False),
                                   ("torrent_enable_lsd", False, "enable_lsd", False),
                                   ("torrent_enable_upnp", False, "enable_natpmp", False)):
        put(page, key, not value if isinstance(value, bool) else value + 10)
        put(page, key, value)
        assert core.torrents.session.get_settings()[name] == want, key
    put(page, "torrent_stall_minutes", 3)
    assert core.torrents.cfg["stall_minutes"] == 3
    put(page, "torrent_listen_port", 0)
    assert core.torrents.cfg["listen_port"] == 0


def test_the_log_level_applies_at_once(page):
    import logging
    put(page, "log_level", "ERROR")
    levels = {logging.getLogger().level, logging.getLogger("ezgd").level}
    put(page, "log_level", "INFO")
    assert logging.ERROR in levels


def test_hidden_games_show_up_everywhere_when_switched_on(page, qtbot, monkeypatch):
    win, core, loads = page.win, page.core, []
    popular = win.pages["wishlist"].popular
    popular._asked = True
    monkeypatch.setattr(win.pages["home"], "load", lambda *a: loads.append("home"))
    monkeypatch.setattr(popular, "load", lambda *a: loads.append("popular"))
    monkeypatch.setattr(win.pages["games"], "reload", lambda *a: loads.append("games"))
    for key, name in (("hide_adult_games", "hide_adult"), ("hide_withdrawn_games", "hide_withdrawn")):
        loads.clear()
        put(page, key, False)
        assert getattr(core.registry, name) is False
        qtbot.waitUntil(lambda: sorted(loads) == ["games", "home", "popular"], timeout=5000)


def test_switching_a_site_leaves_the_others_alone(page, qtbot):
    """A site of your own that is off stayed off only until another site was switched."""
    core = page.core
    put(page, "sources_enabled", {**core.settings.get("sources_enabled"), "site:x": False})
    qtbot.waitUntil(lambda: "site:x" in page._shown["sources_enabled"], timeout=5000)
    page.source_checks["steamrip"].click()
    qtbot.waitUntil(lambda: core.settings.get("sources_enabled")["steamrip"] is False, timeout=5000)
    assert core.settings.get("sources_enabled")["site:x"] is False
    qtbot.waitUntil(lambda: "steamrip" not in [a.id for a in core.registry.active()], timeout=5000)   # (just after)


@pytest.mark.skipif(not IS_LINUX, reason="Proton")
def test_another_steam_folder_brings_its_proton_versions(page, qtbot, tmp_path):
    steam = tmp_path / "OtherSteam"
    (steam / "steamapps").mkdir(parents=True)
    proton = steam / "compatibilitytools.d" / "GE-Proton99-1"
    proton.mkdir(parents=True)
    (proton / "proton").write_text("#!/bin/sh\n")
    (proton / "proton").chmod(0o755)
    (proton / "compatibilitytool.vdf").write_text(
        '"compatibilitytools"{"compat_tools"{"GE-Proton99-1"{"install_path" "." "display_name" "GE-Proton99-1" '
        '"from_oslist" "windows" "to_oslist" "linux"}}}')
    put(page, "steam_root", str(steam))
    qtbot.waitUntil(lambda: "GE-Proton99-1" in page.env_label.text(), timeout=5000)


def test_a_rar_program_that_is_not_there_is_refused(page, qtbot, monkeypatch):
    said = []
    monkeypatch.setattr(page.actions, "fail", lambda title, e: said.append(title))
    w = page.widgets["unrar_tool"]
    w.setText("/nowhere/unrar")
    w.editingFinished.emit()
    qtbot.waitUntil(lambda: bool(said) and w.text() == "", timeout=5000)
    assert "RAR program" in said[0] and page.core.settings.get("unrar_tool") == ""


@pytest.mark.skipif(not IS_LINUX, reason="XDG autostart")
def test_start_with_the_computer(page, qtbot, tmp_path, monkeypatch):
    from ezgd.library import steamrun
    from ezgd.platform import autostart
    monkeypatch.setattr(steamrun, "HOME", None)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    w = page.simple["start_with_session"]
    w.click()
    qtbot.waitUntil(autostart.enabled, timeout=5000)
    assert "--minimized" in autostart.entry_path().read_text()
    qtbot.wait(200)
    w.click()
    qtbot.waitUntil(lambda: not autostart.enabled(), timeout=5000)
    qtbot.wait(200)
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "file"))     # it cannot be written there
    w.click()
    qtbot.wait(100)
    qtbot.waitUntil(lambda: not w.isChecked(), timeout=5000)          # … then it is not "on" either
    assert page.core.settings.get("start_with_session") is False


def test_the_ad_blocker_switch_reaches_an_open_browser(page, qtbot):
    from ezgd.ui.dialogs import browser
    browser.ADBLOCK.enabled = True
    put(page, "browser_adblock", False)
    qtbot.waitUntil(lambda: browser.ADBLOCK.enabled is False, timeout=5000)
    put(page, "browser_adblock", True)
    qtbot.waitUntil(lambda: browser.ADBLOCK.enabled is True, timeout=5000)


def test_notifications_and_look(page, qtbot, monkeypatch):
    from ezgd.ui import theme
    win, shown = page.win, []

    class Tray:
        def showMessage(self, *a):                                    # noqa: N802
            shown.append(a)

        def __getattr__(self, _n):
            return lambda *a, **k: None
    monkeypatch.setattr(win, "tray", Tray())
    monkeypatch.setattr(win, "isActiveWindow", lambda: False)
    win._on_event("notify", ("Done", "A game", {}))
    assert len(shown) == 1
    put(page, "notifications_enabled", False)
    qtbot.waitUntil(lambda: win.settings["notifications_enabled"] is False, timeout=5000)
    win._on_event("notify", ("Done", "A game", {}))
    assert len(shown) == 1
    put(page, "theme_accent", "cyan")
    qtbot.waitUntil(lambda: theme.CURRENT.accent == theme.ACCENTS["cyan"], timeout=5000)
    put(page, "theme_contrast", "midnight")
    qtbot.waitUntil(lambda: theme.CURRENT.bg0 == "#05060a", timeout=5000)
    theme.apply_theme(QApplication.instance())


def test_the_app_version_row_offers_the_next_step(page):
    asked = []
    for name in ("_check_app_update", "_download_app_update", "_install_app_update", "_open_release_page"):
        setattr(page, name, lambda n=name: asked.append(n))
    new = {"version": "9.9.9", "newer": True, "page": "https://example.org"}
    for st, text in (({"latest": {"version": "0.0.1", "newer": False}}, "Check for updates"),
                     ({"latest": new, "can_install": True}, "Download update"),
                     ({"latest": new, "can_install": True, "staged": True}, "Restart and update"),
                     ({"latest": new, "can_install": False}, "Get it")):
        page._app_status({"current": "1.0", "packaged": True, **st})
        assert page.version_btn.text() == text
        page.version_btn.click()
    assert asked == ["_check_app_update", "_download_app_update", "_install_app_update", "_open_release_page"]


def test_limits_on_the_downloads_page_are_saved_once(ui, qtbot):  # noqa: F811
    """The speed is one limit for direct downloads and torrents; how many at once is another way to the same setting."""
    win, core, _ = ui
    win.navigate("downloads")
    seen = []
    core.settings.subscribe(lambda k, v: seen.append((k, v)))
    page = win.pages["downloads"]
    page.concurrency.setCurrentIndex(page.concurrency.findData(5))
    qtbot.waitUntil(lambda: core.settings.get("max_concurrent_downloads") == 5, timeout=5000)
    qtbot.waitUntil(lambda: bool(seen), timeout=5000)              # (told to the others a moment after it is saved)
    assert seen == [("max_concurrent_downloads", 5)]
    page.limit.setCurrentIndex(page.limit.findData(5120))
    qtbot.waitUntil(lambda: core.settings.get("torrent_download_limit_kbps") == 5120, timeout=5000)
    qtbot.waitUntil(lambda: len(seen) == 3, timeout=5000)
    assert core.settings.get("http_speed_limit_kbps") == 5120
    win.navigate("settings")                                       # … and Settings shows the same
    qtbot.waitUntil(lambda: win.pages["settings"].speed.currentData() == 5120, timeout=5000)


def test_night_and_playing_speed_on_the_short_page(page, qtbot):
    core = page.core
    assert not page.night_from.isEnabled()
    page.night.click()
    qtbot.waitUntil(lambda: core.settings.get("download_hours") is True and page.night_from.isEnabled(), timeout=5000)
    page.night_from.setCurrentIndex(page.night_from.findData("23:00"))
    qtbot.waitUntil(lambda: core.settings.get("download_from") == "23:00", timeout=5000)
    page.play_slow.click()
    qtbot.waitUntil(lambda: core.settings.get("play_speed_limit_kbps") == 5120, timeout=5000)
    put(page, "play_speed_limit_kbps", 2048)                       # another speed, set on the Advanced page …
    qtbot.waitUntil(lambda: "2 MB/s" in page.play_row.text.text(), timeout=5000)
    page.play_slow.click()
    qtbot.waitUntil(lambda: core.settings.get("play_speed_limit_kbps") == 0, timeout=5000)
    page.play_slow.click()                                         # … is the one that comes back
    qtbot.waitUntil(lambda: core.settings.get("play_speed_limit_kbps") == 2048, timeout=5000)


def test_couch_mode_settings_have_topics(ui, qtbot):  # noqa: F811
    """Topics on the left, the picked one's settings on the right: a few everyday ones, the rest under Advanced."""
    from ezgd.ui.couch import T_SETTINGS
    from test_couch_ui import _open_couch
    win, core, _ = ui
    couch = _open_couch(win, qtbot)
    couch._switch_tab(T_SETTINGS, force=True)
    page = couch.current_page()
    couch.zone = "main"
    titles = [t.title for t in page.topics]
    assert titles == ["Downloads", "Games", "App", "Advanced settings"] and page.side == "topics"
    assert page.items[0].label == "Games folder"
    couch.command("down")                                             # the next topic: its settings show right away
    assert page.items[0].label == "When a game has an update" and page.side == "topics"
    couch.grab()
    before = page.items[0].value
    couch.command("right")                                            # into them
    assert page.side == "rows" and page.items[0].value == before      # (nothing changed by going there)
    couch.command("right")                                            # a choice: ◂ ▸ change it
    assert page.items[0].value != before
    couch.command("down")
    couch.command("left")                                             # a switch: ◂ goes back to the topics
    assert page.side == "topics" and page.topic == 1
    couch.command("down")
    couch.command("down")
    couch.command("a")
    couch.command("down")
    couch.command("a")                                                # Advanced settings → its second topic
    assert page.advanced and page.topic == 1 and page.side == "rows"
    couch.grab()
    couch.command("b")                                                # rows → topics → the everyday ones
    couch.command("b")
    assert not page.advanced and page.topics[page.topic].title == "Advanced settings"
    assert couch.current_page() is page and couch.zone == "main"
    couch.command("b")
    assert couch.zone == "top"
    couch.grab()                                                      # with the mouse: a topic, then a switch
    from ezgd.ui.couch.settings import TOPIC_HIT
    assert {i for _r, kind, i in couch._hit if kind == "page" and i >= TOPIC_HIT} == {TOPIC_HIT + k for k in range(4)}
    page.hit(TOPIC_HIT + 1, True)
    row = next(k for k, it in enumerate(page.items) if it.label == "Ask before starting a game")
    old = core.settings.get("confirm_before_launch")
    page.hit(row, True)
    qtbot.waitUntil(lambda: core.settings.get("confirm_before_launch") is (not old), timeout=5000)
    couch.force_close()


def test_every_couch_setting_has_one_place_and_works(ui, qtbot):  # noqa: F811
    from ezgd.ui.couch import T_SETTINGS, T_STORE
    from ezgd.ui.couch.settings_topics import ADVANCED_TOPICS, EVERYDAY_TOPICS, switches
    from test_couch_ui import _open_couch
    win, core, _ = ui
    couch = _open_couch(win, qtbot)
    couch._switch_tab(T_SETTINGS, force=True)
    page = couch.current_page()
    couch.zone = "main"
    seen = []
    for advanced, topics in ((False, EVERYDAY_TOPICS), (True, ADVANCED_TOPICS)):
        for n, topic in enumerate(topics):
            page.show(advanced, n, "rows")
            couch.grab()
            assert not couch._paint_failed and any(it.focusable for it in page.items)
            seen += [it.label for it in page.items]
            for key, text in switches(topic):                         # every switch there works
                if key == "own_overlay":
                    continue
                page.focus = next(k for k, it in enumerate(page.items) if it.label == text)
                old = core.settings.get(key)
                couch.command("a")
                qtbot.waitUntil(lambda k=key, o=old: core.settings.get(k) is (not o), timeout=5000)
    assert len(seen) == len(set(seen))
    qtbot.wait(300)
    assert not couch.pages[T_STORE].loaded                            # (18+ games were switched: read again)
    couch.force_close()
