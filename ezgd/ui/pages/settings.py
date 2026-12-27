"""Settings: a short page of what most people ever change, and everything else behind "Advanced settings" (one topic
at a time). Find a setting looks through all of it. Every change is saved immediately and applied live."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QBoxLayout, QButtonGroup, QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QLabel,
                               QInputDialog, QLineEdit, QMessageBox, QProgressBar, QPushButton, QScrollArea, QSlider,
                               QSpinBox, QStackedWidget, QVBoxLayout, QWidget)

from ezgd.platform import IS_WINDOWS
from ezgd.core.fsutil import format_bytes
from ezgd.core.settings import ACCENTS
from ezgd.platform import ez_proton
from ezgd.ui import theme
from ezgd.ui.dialogs.misc import EventsDialog, open_folder
from ezgd.ui.icons import icon
from ezgd.ui.widgets.common import FlowLayout, being_typed, button, label, relative_time
from ezgd.ui.widgets.page_head import GAP, SIDE, PageHead, SearchBox
from ezgd.ui.widgets.setting_rows import Choice, NoWheel, Number, Section, SettingRow, SpeedLimit, Switch, speed_text

PLACES = [("downloads", "Downloads", "download"), ("torrents", "Torrents", "magnet"),
          ("sources", "Game sources", "search"), ("playing", "Playing", "gamepad"),
          ("saves", "Updates & saves", "save"), ("fixing", "Fixing games", "wrench"),
          ("look", "Look & window", "star"), ("couch", "Couch mode", "tv"), ("app", "App & maintenance", "settings")]
# a setting that does nothing while another one is off (or not at a value): greyed out then
NEEDS = {
    "download_from": ("download_hours", bool),
    "download_dir": ("downloads_in_game_folder", lambda v: not v),
    "browser_adblock_auto_update": ("browser_adblock", bool),
    "auto_update_games": ("check_game_updates", bool),
    "check_new_games": ("hidden_tests", bool),
    "couch_resolution": ("couch_window", lambda v: v == "custom"),
    "couch_intro_sound": ("couch_intro", bool),
    "couch_intro_volume": ("couch_intro", bool),
    "couch_sounds_volume": ("couch_sounds", bool),
}


def _row(*widgets, stretch: bool = True) -> QWidget:
    """Widgets side by side."""
    w = QWidget()
    lay = QHBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(8)
    for x in widgets:
        lay.addWidget(x, 1 if isinstance(x, (QLineEdit, QLabel)) else 0)
    if stretch and not any(isinstance(x, (QLineEdit, QLabel)) for x in widgets):
        lay.addStretch(1)
    return w


class SettingsPage(QWidget):
    def __init__(self, actions, paths, parent=None):
        super().__init__(parent)
        self.actions = actions
        self.bridge = actions.bridge
        self.paths = paths
        self.widgets: dict[str, QWidget] = {}            # every setting's control on the Advanced pages
        self.simple: dict[str, QWidget] = {}             # the ones on the short page
        self.rows: dict[str, SettingRow] = {}
        self._shown: dict = {}                           # the values shown now (loaded, or just saved)
        self._loading = False
        self._no_wheel = NoWheel(self)
        self._play_limit = 5120                          # KB/s while a game runs, when that is switched on
        self.advanced = False
        self.place = PLACES[0][0]
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        head = PageHead("Settings")
        self.title = head.title
        self.find = head.add(SearchBox("Find a setting, like speed or folder"), 1)
        self.find.textChanged.connect(self._filter)
        self.back_btn = head.add(button("Simple settings", "back", on_click=self.show_simple))
        self.back_btn.setFixedHeight(44)
        outer.addWidget(head)
        self.views = QStackedWidget()
        outer.addWidget(self.views, 1)
        self._sections: list[Section] = []
        self.simple_view, self.columns = self._two_columns()
        self.views.addWidget(self.simple_view)
        adv = QWidget()
        al = QHBoxLayout(adv)
        al.setContentsMargins(SIDE, 0, 0, 0)
        al.setSpacing(0)
        self.nav = QWidget()
        self.nav.setFixedWidth(178)
        nl = QVBoxLayout(self.nav)
        nl.setContentsMargins(0, 4, 0, 0)
        nl.setSpacing(3)
        self.nav_group = QButtonGroup(self)
        self.nav_buttons: dict[str, QPushButton] = {}
        for key, text, ic in PLACES:
            b = QPushButton("  " + text.replace("&", "&&"))
            b.setObjectName("settingsNav")
            b.setCheckable(True)
            b.setIcon(icon(ic, theme.CURRENT.muted))
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, k=key: self.show_advanced(k))
            self.nav_group.addButton(b)
            self.nav_buttons[key] = b
            nl.addWidget(b)
        nl.addStretch(1)
        al.addWidget(self.nav)
        self.advanced_view, self.lay = self._scroll(left=18)
        al.addWidget(self.advanced_view, 1)
        self.views.addWidget(adv)
        self.no_match = label("No setting matches that.", "muted")
        self.no_match.hide()
        self.lay.addWidget(self.no_match)
        self._app_update: dict = {}
        self._build_simple()
        self._build()
        self.lay.addStretch(1)
        self._ask_core()
        self.show_simple()

    def _two_columns(self) -> tuple[QScrollArea, list[QVBoxLayout]]:
        """The short page: two columns next to each other, under each other in a small window."""
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        self._pair = QBoxLayout(QBoxLayout.LeftToRight, body)
        self._pair.setContentsMargins(SIDE, 0, SIDE, 20)
        self._pair.setSpacing(GAP)
        cols = []
        for _ in range(2):
            col = QVBoxLayout()
            col.setSpacing(GAP)
            self._pair.addLayout(col, 1)
            cols.append(col)
        area.setWidget(body)
        return area, cols

    def resizeEvent(self, e) -> None:                                            # noqa: N802
        super().resizeEvent(e)
        self._pair.setDirection(QBoxLayout.LeftToRight if self.width() >= 880 else QBoxLayout.TopToBottom)

    @staticmethod
    def _scroll(left: int = SIDE) -> tuple[QScrollArea, QVBoxLayout]:
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        side = QHBoxLayout(body)                         # (rows stay readable on a wide window)
        side.setContentsMargins(left, 0, SIDE, 20)
        col = QWidget()
        col.setMaximumWidth(860)
        lay = QVBoxLayout(col)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(GAP)
        side.addWidget(col, 1)
        side.addStretch(0)
        area.setWidget(body)
        return area, lay

    # -------------------------------------------------------- simple / advanced
    def show_simple(self) -> None:
        self.advanced = False
        self._show_view()

    def show_advanced(self, place: str | None = None) -> None:
        self.advanced = True
        self.place = place or self.place
        self._show_view()
        self.advanced_view.verticalScrollBar().setValue(0)

    def _show_view(self) -> None:
        """The short page, one Advanced topic, or — while something is typed in Find — every setting that matches."""
        words = self.find.text().casefold().split()
        self.views.setCurrentIndex(1 if words or self.advanced else 0)
        self.nav.setVisible(not words)
        self.back_btn.setVisible(self.advanced and not words)
        self.title.setText("Search results" if words else "Advanced settings" if self.advanced else "Settings")
        self.nav_buttons[self.place].setChecked(True)
        found = False
        names = {k: t for k, t, _i in PLACES}
        for s in self._sections:
            ok = s.narrow(words)
            s.setVisible(ok if words else s.place == names[self.place])
            s.place_label.setVisible(bool(words))
            found |= ok
        self.no_match.setVisible(bool(words) and not found)

    def _filter(self, _text: str) -> None:
        self._show_view()
        self.advanced_view.verticalScrollBar().setValue(0)

    # -------------------------------------------------------------- saving
    def _save(self, key: str, value) -> None:
        if self._loading:
            return
        self._shown[key] = value
        self.bridge.call(self.bridge.core.set_setting(key, value), None, lambda e: self._refused(key, e))

    def _save_new(self, key: str, value) -> bool:
        """Save a typed value — only when it is another one (leaving the box is not a change)."""
        if self._loading or self._shown.get(key) == value:
            return False
        self._save(key, value)
        return True

    def _refused(self, key: str, err) -> None:
        """The value was not taken: say why, and show what is really set again."""
        row = self.rows.get(key)
        name = row.title.text() if row is not None else key
        self.actions.fail(f"“{name}” was not changed", err)
        self.bridge.call(self.bridge.core.get_settings(), lambda s: self.load(s, info=False, typed=True), owner=self)

    def _own_overlay_toggled(self, on: bool) -> None:
        """Our overlay: the first time it is switched on, say in two lines what it does, then set the Steam client
        bridge up (Steam restarts once) — the box only stays ticked when that worked."""
        if self._loading:
            return
        box = self.widgets["own_overlay"]
        if not on:
            self._save("own_overlay", False)
            return

        def undo(err=None) -> None:
            box.blockSignals(True)
            box.setChecked(False)
            box.blockSignals(False)
            if err is not None:
                self.actions.fail("Our overlay could not be switched on", err)

        def go() -> None:
            self.actions.toasts.show("Our overlay", "Setting it up — Steam restarts once…")
            self.bridge.call(self.bridge.core.friends.bridge_setup(),
                             lambda st: (self._save("own_overlay", True),
                                         self.actions.toasts.show("Our overlay is on", "Chats and invites are in the "
                                                                  "quick menu.", "success")) if st.get("ready") else
                             undo(RuntimeError("Steam did not come back with it — start Steam and try again.")),
                             undo, owner=self)

        def checked(st: dict) -> None:
            if st.get("set_up") and st.get("ready"):
                self._save("own_overlay", True)             # set up before: no questions
                return
            from ezgd.platform.steambridge import FIRST_TIME
            r = QMessageBox.question(self, "Our overlay", "\n".join(FIRST_TIME),
                                     QMessageBox.Ok | QMessageBox.Cancel, QMessageBox.Ok)
            go() if r == QMessageBox.Ok else undo()
        self.bridge.call(self.bridge.core.friends.bridge_status(), checked, undo, owner=self)

    # ---------------------------------------------------------- building rows
    def _section(self, place: str, title: str, text: str = "") -> Section:
        s = Section(title, text, dict((k, t) for k, t, _i in PLACES)[place])
        self.lay.addWidget(s)
        self._sections.append(s)
        return s

    def _simple_section(self, title: str, column: int, text: str = "") -> Section:
        s = Section(title, text)
        self.columns[column].addWidget(s)
        return s

    def _calm(self, w: QWidget) -> QWidget:
        w.installEventFilter(self._no_wheel)
        return w

    def _put(self, s: Section, key: str, title: str, text: str, w: QWidget, tip: str = "", wide: bool = False,
             holder: QWidget | None = None, extra: str = "", simple: bool = False) -> SettingRow:
        row = s.add(SettingRow(title, text, holder or w, tip, wide, extra))
        w.setAccessibleName(title)
        if simple:
            self.simple[key] = w
        else:
            self.widgets[key] = w
            self.rows[key] = row
        return row

    def _check(self, s: Section, key: str, title: str, text: str = "", tip: str = "", simple: bool = False,
               extra: str = "") -> QCheckBox:
        w = Switch(title)
        w.toggled.connect(lambda v: self._save(key, v))
        self._put(s, key, title, text, w, tip, simple=simple, extra=extra)
        return w

    def _spin(self, s: Section, key: str, title: str, lo: int, hi: int, text: str = "", suffix: str = "",
              special: str = "", step: int = 1, tip: str = "") -> QSpinBox:
        w = self._calm(Number())
        w.setRange(lo, hi)
        w.setSingleStep(step)
        if suffix:
            w.setSuffix(suffix)
        if special:
            w.setSpecialValueText(special)
        w.valueChanged.connect(lambda v: self._save_new(key, v))      # (typed, or one press on an arrow)
        w.setFixedWidth(170)
        self._put(s, key, title, text, w, tip)
        return w

    def _browse(self, w: QLineEdit, title: str, save) -> None:
        d = QFileDialog.getExistingDirectory(self, title, w.text() or str(Path.home()))
        if d:
            w.setText(d)
            save()

    def _folder(self, s: Section, key: str, title: str, text: str = "", hint: str = "", simple: bool = False,
                tip: str = "") -> QLineEdit:
        w = QLineEdit()
        w.setPlaceholderText(hint)

        def save() -> None:
            self._save_new(key, w.text().strip())
        w.editingFinished.connect(save)
        self._put(s, key, title, text, w, tip, wide=True, simple=simple,
                  holder=_row(w, button("Browse…", "folder", on_click=lambda: self._browse(w, title, save))))
        return w

    def _volume(self, s: Section, key: str, title: str, sample: bool) -> QSlider:
        """A 0–100 % slider; ``sample``: play a couch sound at the new volume when it is let go."""
        w = self._calm(QSlider(Qt.Horizontal))
        w.setRange(0, 100)
        w.setSingleStep(1)
        w.setPageStep(5)
        w.setFixedSize(200, 22)
        value = label("0 %", "muted")
        value.setFixedWidth(48)
        w.valueChanged.connect(lambda v: value.setText(f"{v} %"))

        def save() -> None:
            if self._save_new(key, w.value()) and sample:
                from ezgd.ui import couch_sounds
                couch_sounds.preview(w.value())
        w.sliderReleased.connect(save)
        w.valueChanged.connect(lambda _v: None if w.isSliderDown() else save())     # keys / clicks on the track
        self._put(s, key, title, "", w, holder=_row(w, value))
        return w

    def _choice(self, items: list[tuple], on_pick, other=str) -> QComboBox:
        """A list of (value, text). ``other``: how a value that is not in the list is written when it is set."""
        w = self._calm(Choice())
        for value, text in items:
            w.addItem(text, value)
        w.other = other
        w.currentIndexChanged.connect(lambda _i: None if self._loading else on_pick(w.currentData()))
        w.setMinimumWidth(170)
        w.setMaximumWidth(280)
        return w

    def _combo(self, s: Section, key: str, title: str, items: list[tuple], text: str = "", other=str,
               simple: bool = False, tip: str = "") -> QComboBox:
        w = self._choice(items, lambda v: self._save(key, v), other)
        self._put(s, key, title, text, w, tip, simple=simple)
        return w

    def _line(self, s: Section, *widgets, extra: str = "") -> SettingRow:
        """A row without a name: an information text and / or buttons."""
        return s.add(SettingRow(control=_row(*widgets), wide=True, extra=extra))

    def _accents(self, group: QButtonGroup) -> QWidget:
        dots = []
        for key, color in ACCENTS.items():
            b = QPushButton()
            b.setCheckable(True)
            b.setFixedSize(30, 30)
            b.setToolTip(key.title())
            b.setAccessibleName(key.title())
            b.setStyleSheet(f"QPushButton {{ background: {color}; border-radius: 15px; border: 2px solid transparent; }}"
                            f"QPushButton:checked {{ border: 3px solid white; }}"
                            f"QPushButton:focus {{ border: 2px solid {theme.CURRENT.text}; }}")
            b.clicked.connect(lambda _=False, k=key: self._save("theme_accent", k))
            b.setProperty("accent", key)
            group.addButton(b)
            dots.append(b)
        return _row(*dots, stretch=False)

    # ------------------------------------------------------------ the short page
    def _build_simple(self) -> None:
        s = self._simple_section("Downloads", 0)
        self._folder(s, "install_dir", "Where games are saved", " ", simple=True)
        self.folder_info = s.rows[-1]
        self._combo(s, "max_concurrent_downloads", "Downloads at the same time",
                    [(n, str(n)) for n in range(1, 9)], "The others wait for their turn", simple=True)
        self.speed = self._calm(SpeedLimit(self._speed_picked))
        self.speed.setMinimumWidth(170)
        s.add(SettingRow("Download speed", "Set a limit if it slows down your internet", self.speed))
        self.play_slow = Switch("Slow down while I play")
        self.play_slow.toggled.connect(self._play_slow_picked)
        self.play_row = s.add(SettingRow("Slow down while I play", "", self.play_slow))
        self.night = Switch("Download only at night")
        self.night.toggled.connect(lambda on: self._save("download_hours", on))
        times = [(f"{h:02}:00", f"{h}:00") for h in range(24)]
        self.night_from, self.night_to = (self._choice(times, lambda v, k=k: self._save(k, v))
                                          for k in ("download_from", "download_to"))
        for w, what in ((self.night_from, "Start downloading at"), (self.night_to, "Stop downloading at")):
            w.setAccessibleName(what)
            w.setMinimumWidth(84)
        self.night_row = s.add(SettingRow("Download only at night", "Starts and stops by itself", _row(
            self.night_from, label("to", "muted"), self.night_to, self.night)))
        self._check(s, "delete_archive_after_extract", "Delete the download once the game is unpacked",
                    "Saves space. Your game is not affected.", simple=True)
        s = self._simple_section("Games", 1)
        self.updates = self._choice([("auto", "Install them for me"), ("tell", "Just tell me"), ("off", "Don't check")],
                                    self._updates_picked)
        s.add(SettingRow("When a game has an update", "Your saves are backed up first." if not IS_WINDOWS else "",
                         self.updates))
        if not IS_WINDOWS:
            self._check(s, "auto_backup_saves", "Back up my saves", "After playing, and before a game is updated or "
                        "removed.", simple=True)
        self._check(s, "confirm_before_launch", "Ask before starting a game", simple=True)
        s = self._simple_section("App", 1)
        self.accent_group_simple = QButtonGroup(self)
        s.add(SettingRow("Colour", "", self._accents(self.accent_group_simple)))
        self._check(s, "notifications_enabled", "Desktop notifications", "When a download finishes or needs you.",
                    simple=True)
        self._check(s, "start_with_session", "Start with the computer", "Runs quietly in the tray and finishes your "
                    "downloads.", simple=True)
        self.version_btn = button("Check for updates", "refresh", on_click=self._version_clicked)
        self.version_row = s.add(SettingRow("App version", "", self.version_btn))
        s = self._simple_section("Something not working?", 1)
        self.system_row = s.add(SettingRow("System check", "Checking…",
                                           button("Open…", "check", on_click=self._system_check)))
        s = self._simple_section("Advanced settings", 0, "Everything else, one topic at a time")
        topics = FlowLayout(spacing=8)
        for key, text, _ic in PLACES:
            topics.addWidget(button(text.replace("&", "&&"), on_click=lambda k=key: self.show_advanced(k)))
        s.lay.addSpacing(8)
        s.lay.addLayout(topics)
        s.lay.addSpacing(12)
        for col in self.columns:
            col.addStretch(1)
        self.more_btn = topics.itemAt(0).widget()

    def _speed_picked(self, kbps) -> None:
        """One limit for everything: direct downloads and torrents."""
        if kbps is not None:
            self._save("http_speed_limit_kbps", kbps)
            self._save("torrent_download_limit_kbps", kbps)

    def _play_slow_picked(self, on: bool) -> None:
        """The speed itself is on the Advanced page; 5 MB/s to start with."""
        self._save("play_speed_limit_kbps", self._play_limit if on else 0)

    def _updates_picked(self, how: str) -> None:
        self._save("auto_update_games", how == "auto")
        self._save("check_game_updates", how != "off")

    def _version_clicked(self) -> None:
        st, latest = self._app_update, self._app_update.get("latest") or {}
        if st.get("staged") and st.get("can_install"):
            self._install_app_update()
        elif latest.get("newer") and st.get("can_install"):
            self._download_app_update()
        elif latest.get("newer") and latest.get("page"):
            self._open_release_page()
        else:
            self._check_app_update()

    # ---------------------------------------------------------- the Advanced pages
    def _build(self) -> None:
        self._build_downloads()
        self._build_torrents()
        self._build_sources()
        self._build_playing()
        self._build_saves()
        self._build_fixing()
        self._build_look()
        self._build_couch()
        self._build_app()

    def _build_downloads(self) -> None:
        s = self._section("downloads", "Folders")
        self._folder(s, "install_dir", "Games folder", "Every game gets its own folder in here.")
        self._check(s, "downloads_in_game_folder", "Download into the game's own folder",
                    "The download and the unpacked game share one folder. Off: downloads go to the folder below.")
        self._folder(s, "download_dir", "Separate download folder", "Used when the setting above is off.")
        self.cleanup_btn = button("Look for them…", "trash", on_click=self._cleanup)
        s.add(SettingRow("Left-over archives", "Downloads of games that are already unpacked but still on the disk.",
                         self.cleanup_btn, extra="delete archives clean up space"))
        s = self._section("downloads", "Queue and speed")
        self._spin(s, "max_concurrent_downloads", "Downloads at the same time", 1, 16,
                   "The in-app browser's downloads count too. The others wait for their turn.",
                   tip="Simultaneous downloads")
        self._spin(s, "http_speed_limit_kbps", "Speed limit for direct downloads", 0, 10_000_000,
                   "Shared by all of them. Torrents have their own limit.", " KiB/s", "unlimited", 256)
        self._spin(s, "play_speed_limit_kbps", "Speed limit while a game runs", 0, 10_000_000,
                   "Keeps online games from lagging. Your normal limits come back when the game ends.", " KiB/s",
                   "no change", 256)
        self._check(s, "download_hours", "Only download at certain hours",
                    "Outside them downloads wait and continue by themselves. Ones you paused stay paused.",
                    extra="schedule night")
        times = [(f"{h:02d}:{m:02d}",) * 2 for h in range(24) for m in (0, 30)]
        a, b = (self._choice(times, lambda v, k=k: self._save(k, v)) for k in ("download_from", "download_to"))
        for w in (a, b):
            w.setMinimumWidth(90)
        self._put(s, "download_from", "Download hours", "May go past midnight, for example 22:00 to 07:00.", a,
                  holder=_row(a, label("to", "muted"), b))
        self.widgets["download_to"] = b
        b.setAccessibleName("Download hours end")
        self._spin(s, "http_max_retries", "Retries", 0, 20, "How often a broken download is tried again.")
        self._spin(s, "http_timeout_seconds", "Network timeout", 5, 300, "How long to wait for a site that does not "
                   "answer.", " s")
        s = self._section("downloads", "Extraction", "Archives are unpacked safely; nothing in them is run.")
        self._check(s, "auto_extract", "Unpack games when the download finishes")
        self._check(s, "extract_into_install_dir", "Unpack into the games folder", "Off: next to the archive.")
        self._check(s, "delete_archive_after_extract", "Delete the archive afterwards",
                    "Only when all of it was unpacked without errors.")
        tool = QLineEdit()
        tool.setPlaceholderText("found automatically")
        tool.editingFinished.connect(lambda: self._save_new("unrar_tool", tool.text().strip()))
        self._put(s, "unrar_tool", "RAR program", "Only needed if unrar or 7-Zip is not found by itself.", tool,
                  wide=True, holder=_row(tool, button("Browse…", "folder", on_click=lambda: self._pick_tool(tool))))

    def _build_torrents(self) -> None:
        s = self._section("torrents", "Speed", "Torrents are downloaded by the app itself. How fast they are depends "
                                               "on how many people share them.")
        self._spin(s, "torrent_download_limit_kbps", "Download limit", 0, 10_000_000, "", " KiB/s", "unlimited", 256)
        self._spin(s, "torrent_upload_limit_kbps", "Upload limit", 0, 10_000_000, "", " KiB/s", "unlimited", 64)
        self._check(s, "torrent_seed_after_complete", "Keep sharing after a torrent is finished", extra="seed seeding")
        s = self._section("torrents", "Connections")
        self._spin(s, "torrent_listen_port", "Port", 0, 65535, special="random", tip="Listen port")
        self._spin(s, "torrent_max_connections", "Most connections at once", 10, 5000)
        self._check(s, "torrent_enable_upnp", "Open the port on the router automatically", "UPnP / NAT-PMP")
        self._check(s, "torrent_enable_dht", "Find people without a tracker", "DHT")
        self._check(s, "torrent_enable_lsd", "Find people on the local network", "Local peer discovery")
        self._spin(s, "torrent_stall_minutes", "Report a stuck torrent after", 1, 240, "", " min")

    def _build_sources(self) -> None:
        s = self._section("sources", "Sources", "Switch a site off to leave it out of search and lists.")
        self.source_checks: dict[str, QCheckBox] = {}
        for sid, name, site in (("onlinefix", "OnlineFix", "online-fix.me"), ("steamrip", "SteamRIP", "steamrip.com"),
                                ("crackedgames", "Cracked-Games", "cracked-games.org"),
                                ("fitgirl", "FitGirl Repacks", "fitgirl-repacks.site"),
                                ("ankergames", "AnkerGames", "ankergames.net")):
            c = Switch(name)
            c.toggled.connect(self._sources_changed)
            self.source_checks[sid] = c
            s.add(SettingRow(name, site, c))
        self.custom_holder = QVBoxLayout()
        self.custom_holder.setSpacing(4)
        cw = QWidget()
        cw.setLayout(self.custom_holder)
        s.add(SettingRow("Your own sites", "WordPress game sites with a public list of posts, like SteamRIP.", cw,
                         wide=True))
        self._line(s, button("Add a site…", "plus", on_click=self._add_site))
        s = self._section("sources", "What is shown")
        self._check(s, "hide_adult_games", "Hide 18+ games", "Games the site itself marks as adult.", extra="nsfw")
        self._check(s, "hide_withdrawn_games", "Hide games that were closed by the site",
                    "OnlineFix closes a guide when another release replaces it.", extra="withdrawn guide")
        self._spin(s, "cache_ttl_minutes", "Load lists again after", 1, 10080, "Until then the last list is shown "
                   "again.", " min", tip="Reuse listings for")
        s = self._section("sources", "In-app browser")
        self._check(s, "browser_adblock", "Block ads and pop-ups", "The browser window has this switch too.",
                    extra="adblock blocker")
        self._check(s, "browser_adblock_auto_update", "Keep the block list up to date", "Looks for a newer one once a "
                    "day.")
        self.adblock_info = label("", "small", wrap=True)
        self.adblock_btn = button("Update now", "refresh", "ghost", on_click=self._update_adblock)
        self._line(s, self.adblock_info, self.adblock_btn)

    def _build_playing(self) -> None:
        s = self._section("playing", "While you play")
        self._check(s, "confirm_before_launch", "Ask before starting a game")
        self._check(s, "keep_awake", "Keep the screen on", "While a game runs, and in couch mode. A controller does "
                    "not count as activity to the desktop.")
        if not IS_WINDOWS:
            self._check(s, "steam_input_layout", "Controllers act as a gamepad in games",
                        "Off: Steam may leave them in its desktop mode, where the stick moves the mouse.",
                        "With a Steam Controller or Steam Deck the app asks Steam for the game's own layout while it "
                        "runs and gives the choice back when it ends. Other controllers are read by the game itself.")
            self._check(s, "mangohud_live", "MangoHud ready in every game",
                        "Loaded but hidden, so it can be shown at once. Switch off if a game has trouble with it.",
                        extra="fps counter")
        s = self._section("playing", "Steam")
        own = Switch("Our overlay instead of Steam's")
        own.toggled.connect(self._own_overlay_toggled)
        self._put(s, "own_overlay", "Our overlay instead of Steam's",
                  "The PS / Xbox / Steam button or Shift+Tab opens the app's quick menu over the game: chat, invites, "
                  "volume, switch games. Steam restarts once when you switch it on.", own, extra="quick menu friends")
        if not IS_WINDOWS:
            self._check(s, "launch_through_steam", "Full Steam overlay",
                        "Adds your games to Steam and starts them through it. Steam restarts once; the app asks first.",
                        "The change to Steam is backed up, checked, and put back if Steam does not start normally.")
            self._check(s, "steam_overlay", "Simple Steam overlay", "Friends list only. Changes nothing in Steam.")
            s.add(SettingRow("Remove the app's games from Steam", "Your other Steam games are not touched.",
                             button("Remove…", "trash", on_click=self._remove_steam_shortcuts)))
        self._folder(s, "steam_root", "Steam folder", "", "found automatically")
        self.env_label = label("", "small", wrap=True)
        self._line(s, self.env_label)
        self._steam_friends_row(s)
        if IS_WINDOWS:
            return
        s = self._section("playing", "Proton", "Runs Windows games on Linux. Choose a version per game in its "
                                               "Properties.")
        self.ez_busy = False
        if ez_proton.supported():
            self.ez_btn = button("Install EZ-Proton", "download", on_click=self._install_ez)
            s.add(SettingRow("EZ-Proton", f"{ez_proton.NAME}, based on {ez_proton.BASE} with controller and logging "
                             f"fixes. {format_bytes(ez_proton.SIZE)}.",
                             _row(self.ez_btn, button("Import fixes…", "folder", "ghost", on_click=self._import_ez),
                                  stretch=False)))
        self.ge_info = SettingRow("GE-Proton", "Checking for updates…")
        self.ge_btn = button("Install latest GE-Proton", "download", on_click=self._install_ge)
        self.ge_btn.setEnabled(False)
        self.ge_info.layout().addWidget(self.ge_btn, 0, Qt.AlignRight | Qt.AlignVCenter)
        s.add(self.ge_info)

    def _build_saves(self) -> None:
        s = self._section("saves", "Game updates")
        self._check(s, "check_game_updates", "Look for new versions of my games", "Every few hours. SteamRIP is only "
                    "checked when you press “Check for updates” in the Library.")
        self._check(s, "auto_update_games", "Install them automatically", "Saves are backed up first. Games that are "
                    "running, or need the browser to download, are left to you.")
        if IS_WINDOWS:
            return
        s = self._section("saves", "Saves")
        self._check(s, "auto_backup_saves", "Back up saves automatically", "After playing, and before updates and "
                    "uninstalls.")
        self._check(s, "keep_more_save_backups", "Keep more than 3 backups per game", "10 automatic, 10 safety and 20 "
                    "you made yourself.")
        self._folder(s, "save_sync_dir", "Synced save folder", "A Syncthing, Nextcloud or Google Drive folder: your "
                     "saves on every PC.", "optional")

    def _build_fixing(self) -> None:
        s = self._section("fixing", "Finding problems")
        if not IS_WINDOWS:
            self._check(s, "hidden_tests", "Test games out of sight", "Test starts run off-screen and muted (KDE "
                        "Plasma). On other desktops you see them.")
            self._check(s, "check_new_games", "Try each new game before its first start", "Out of sight, while nothing "
                        "is running. If it fails, the assistant fixes it before you press Play.")
        self._check(s, "crash_reports", "Keep what happened when a game crashes", "So a crash 20 minutes in can be "
                    "fixed. Stays on this computer.")
        s = self._section("fixing", "Fixes from other players")
        self._check(s, "share_knowledge", "Share what fixed which crash",
                    "Anonymous: the kind of failure, the setting that fixed it and the GPU maker. In return the "
                    "assistant tries what worked for others first.",
                    "No game title and nothing else about you or this computer. Each report is sealed with a new key "
                    "only the app's server can open. A shared fix can only switch known settings, never run anything.")
        self.share_info = label("", "small", wrap=True)
        self._line(s, self.share_info)
        if IS_WINDOWS:
            return
        self._check(s, "protondb_fixes", "Use fixes ProtonDB players reported", "About 70 MB a month. Only safe launch "
                    "options are used.")
        self.pdb_info = label("", "small", wrap=True)
        self.pdb_btn = button("Update now", "refresh", "ghost", on_click=self._update_pdb)
        self._line(s, self.pdb_info, self.pdb_btn, extra="protondb")
        from ezgd.library import script_repair
        if not (script_repair.SUPER_DEEP_READY or self.actions.settings.get("brain_enabled")):
            return
        from ezgd.ui.widgets.super_deep import BrainPanel
        s = self._section("fixing", "Super Deep")
        s.add(SettingRow(control=BrainPanel(self.bridge), wide=True, extra="brain super deep"))
        if script_repair.SUPER_DEEP_READY:
            self._check(s, "brain_code_repairs", "Let The Brain test and apply small Python repairs",
                        "Experimental. Tried in an offline copy first; the original is backed up before a change.")
            self._check(s, "brain_research", "Check official documentation in the background",
                        "The site sees your IP address and the page requested. No game names, scripts or logs are sent.")
            self._check(s, "share_super_deep_outcomes", "Share confirmed Super Deep results",
                        "When sharing is on: success or failure, a hash of the game build, GPU maker, symptom and "
                        "tested setup.")

    def _build_look(self) -> None:
        s = self._section("look", "Look")
        self.accent_group = QButtonGroup(self)
        s.add(SettingRow("Colour", "", self._accents(self.accent_group), extra="accent color theme"))
        self._combo(s, "theme_contrast", "Background", [("dark", "Dark"), ("midnight", "Midnight (darker)")])
        self._combo(s, "card_size", "Size of game pictures", [("compact", "Small"), ("comfortable", "Medium"),
                                                              ("large", "Large")], tip="Game cards")
        self._check(s, "reduce_motion", "Fewer animations")
        s = self._section("look", "Window and system")
        self._check(s, "gpu_acceleration", "GPU acceleration", "Recommended. Couch mode uses it the next time it "
                    "opens, the in-app browser after a restart of the app.",
                    "The graphics card draws instead of the processor: smoother, especially at 4K. If the driver has "
                    "a problem with it, the app goes back to the processor by itself.")
        self._check(s, "notifications_enabled", "Desktop notifications", "When a download finishes or fails.")
        self._check(s, "start_with_session", "Start with the computer", "As an icon in the tray.", extra="autostart")

    def _build_couch(self) -> None:
        s = self._section("couch", "Couch mode display", "Couch mode fills the screen by itself. Change this only if "
                                                         "it does not fit.")
        self._combo(s, "couch_screen", "Screen", self._screens(), other=lambda v: f"{v} (not connected)")
        self._combo(s, "couch_window", "Window", [("fullscreen", "Full screen"), ("borderless", "Borderless window"),
                                                  ("custom", "Custom size")])
        size = lambda r: r.replace("x", " × ")                                             # noqa: E731
        self._combo(s, "couch_resolution", "Custom size", [("", "The screen's size")] + [(r, size(r)) for r in (
            "1280x720", "1600x900", "1920x1080", "2560x1080", "2560x1440", "3440x1440", "3840x1600", "3840x2160",
            "5120x1440")], other=size)
        self._combo(s, "couch_ui_scale", "Interface size", [(v, f"{v} %") for v in (75, 90, 100, 110, 125, 150, 175,
                                                                                    200)], other=lambda v: f"{v} %")
        self._check(s, "couch_steady_frames", "Steady frame rate", "Stops flicker on VRR / FreeSync / G-Sync screens.")
        s = self._section("couch", "Intro and sounds")
        self._check(s, "couch_intro", "Intro video", "2 seconds; any button skips it.")
        self._check(s, "couch_intro_sound", "Intro sound")
        self._volume(s, "couch_intro_volume", "Intro volume", sample=False)
        self._check(s, "couch_sounds", "Menu sounds", "Quiet sounds as you move around and press things.")
        self._volume(s, "couch_sounds_volume", "Menu sound volume", sample=True)
        s = self._section("couch", "Store")
        self._check(s, "couch_controller_only", "Only show games that work with a controller", "Full or partial "
                    "controller support on Steam.")

    @staticmethod
    def _screens() -> list[tuple[str, str]]:
        from ezgd.ui.window_control import real_size
        out = [("", "The app's screen")]
        for sc in QGuiApplication.screens():
            pw, ph = real_size(sc)
            out.append((sc.name(), f"{sc.name()} · {pw}×{ph}"))
        return out

    def _build_app(self) -> None:
        s = self._section("app", "App updates", "New versions come from GitHub and are checked before they are "
                                                "installed. The old one is kept until the new one has started.")
        self._check(s, "check_app_updates", "Look for a new version once a day")
        self.app_update_info = label("", "small", wrap=True)
        self.app_update_bar = QProgressBar()
        self.app_update_bar.setRange(0, 1000)
        self.app_update_bar.hide()
        self.app_check_btn = button("Check now", "refresh", on_click=self._check_app_update)
        self.app_get_btn = button("Download update", "download", "primary", on_click=self._download_app_update)
        self.app_install_btn = button("Restart and update", "update", "primary", on_click=self._install_app_update)
        self.app_page_btn = button("Release page", "external", "ghost", on_click=self._open_release_page)
        for b in (self.app_get_btn, self.app_install_btn, self.app_page_btn):
            b.hide()
        box = QWidget()
        bl = QVBoxLayout(box)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(8)
        bl.addWidget(self.app_update_info)
        bl.addWidget(self.app_update_bar)
        bl.addWidget(_row(self.app_check_btn, self.app_get_btn, self.app_install_btn, self.app_page_btn))
        s.add(SettingRow(control=box, wide=True, extra="version download restart"))
        self.repo_edit = QLineEdit()
        from ezgd.core.selfupdate import DEFAULT_REPO
        self.repo_edit.setPlaceholderText(DEFAULT_REPO)
        self.repo_edit.returnPressed.connect(self._save_repo)
        s.add(SettingRow("GitHub repository", "Leave this as it is unless you build the app yourself.",
                         _row(self.repo_edit, button("Save", "check", on_click=self._save_repo)), wide=True))

        s = self._section("app", "System check", "Tools for unpacking archives and running Windows games.")
        self.system_label = label("Checking…", "small", wrap=True)
        self._line(s, self.system_label, button("Open system check…", "check", on_click=self._system_check))

        s = self._section("app", "Database", "Your settings, downloads and library. Backed up by itself every time "
                                             "the app closes.")
        self.backup_label = label("", "small", wrap=True)
        self._line(s, self.backup_label)
        self._line(s, button("Back up now", "check", on_click=self._backup),
                   button("Restore from backup…", "retry", on_click=self._restore),
                   button("Open data folder", "folder", on_click=lambda: open_folder(self.paths.data)))

        s = self._section("app", "Cache and logs")
        self.cache_label = SettingRow("Saved pages and pictures", " ", button("Clear cache", "trash",
                                                                              on_click=self._clear_cache))
        s.add(self.cache_label)
        self._line(s, button("Open log folder", "folder", on_click=lambda: open_folder(self.paths.logs)),
                   button("Recent errors…", "warning", on_click=self._events),
                   button("Crash reports…", "bug", tooltip="The last crash's error code and report, to copy and send",
                          on_click=self._crash_reports))
        self._combo(s, "log_level", "How much is written to the log", [("DEBUG", "Everything"), ("INFO", "Normal"),
                                                                       ("WARNING", "Warnings"), ("ERROR", "Errors only")],
                    tip="Log level")

        s = self._section("app", "About")
        from ezgd import __version__
        self._line(s, label(f"EZ Game Downloader {__version__}. Respect copyright and the terms of the sites you use. "
                            f"Downloaded programs are never run by themselves.", "small", wrap=True))

    def _ask_core(self) -> None:
        """What only the core knows: your own sites, and the state of the lists and versions shown here."""
        core = self.bridge.core
        self.bridge.call(core.get_sources(), self.load_custom_sources, owner=self)
        self.bridge.call(core.app_updates.status(), self._app_status, owner=self)
        if not IS_WINDOWS:
            self.bridge.call(core.ge_proton_status(), self._ge_status, owner=self)

    # ----------------------------------------------------------------- load
    def _show_value(self, w: QWidget, v, typed: bool) -> None:
        if isinstance(w, QCheckBox):
            w.setChecked(bool(v))
        elif isinstance(w, QSpinBox):
            if typed or not being_typed(w):
                w.setValue(int(v or 0))
        elif isinstance(w, QSlider):
            if not w.isSliderDown():
                w.setValue(int(v or 0))
        elif isinstance(w, QLineEdit):
            if typed or not w.hasFocus():
                w.setText(str(v or ""))
        elif isinstance(w, QComboBox):
            w.show_value(v)

    def load(self, s: dict, info: bool = True, typed: bool = False) -> None:
        """Show these values (``info``: also refresh the system / cache / backup lines, which ask the core;
        ``typed``: also replace what is being typed)."""
        before, self._shown = self._shown, dict(s)
        self._loading = True
        try:
            if info:
                c = self.widgets["couch_screen"]         # (a monitor may have been plugged in)
                c.clear()
                for value, text in self._screens():
                    c.addItem(text, value)
            for widgets in (self.widgets, self.simple):
                for key, w in widgets.items():
                    if key in s:
                        self._show_value(w, s[key], typed)
            for key, (other, on) in NEEDS.items():
                if key in self.rows and other in s:
                    self.rows[key].setEnabled(on(s[other]))
            for sid, c in self.source_checks.items():
                c.setChecked(bool(s.get("sources_enabled", {}).get(sid, True)))
            for g in (self.accent_group, self.accent_group_simple):
                for b in g.buttons():
                    b.setChecked(b.property("accent") == s.get("theme_accent"))
            self._show_simple_values(s)
        finally:
            self._loading = False
        if info or before.get("install_dir") != s.get("install_dir"):
            self.bridge.call(self.bridge.core.folder_status(str(s.get("install_dir") or "")), self._folder_info,
                             lambda _e: None, owner=self)
        if info or before.get("share_knowledge") != s.get("share_knowledge"):
            self.bridge.call(self.bridge.core.sharing.status(), self._crowd_status, owner=self)
        if info:
            self.refresh_info()

    def _show_simple_values(self, s: dict) -> None:
        direct, torrent = int(s.get("http_speed_limit_kbps") or 0), int(s.get("torrent_download_limit_kbps") or 0)
        self.speed.show_limits(direct, torrent)
        play = int(s.get("play_speed_limit_kbps") or 0)
        self._play_limit = play or self._play_limit
        self.play_slow.setChecked(bool(play))
        self.play_row.set_text(f"Down to {speed_text(self._play_limit)}, then full speed again")
        self.night.setChecked(bool(s.get("download_hours")))
        for w, key in ((self.night_from, "download_from"), (self.night_to, "download_to")):
            self._show_value(w, s.get(key) or "", False)
            w.setEnabled(bool(s.get("download_hours")))
        self._show_value(self.updates, "off" if not s.get("check_game_updates") else
                         "auto" if s.get("auto_update_games") else "tell", False)

    def _folder_info(self, st: dict) -> None:
        self.folder_info.set_text(f"{format_bytes(st['free'])} free." if st.get("ok") else
                                  "⚠ Games cannot be saved here. Choose another folder.")

    # ----------------------------------------------------------- Steam friends
    def _steam_friends_row(self, s: Section) -> None:
        """The user's own Steam Web API key: friends' live status in the quick menu and couch mode's Friends tab."""
        from ezgd.platform.steamfriends import KEY_PAGE
        from ezgd.ui.dialogs.misc import open_url
        key = QLineEdit()
        key.setEchoMode(QLineEdit.Password)
        key.setPlaceholderText("Your Steam Web API key")
        key.editingFinished.connect(lambda: self._check_friends()
                                    if self._save_new("steam_web_api_key", key.text().strip()) else None)
        self._put(s, "steam_web_api_key", "Steam friends", "Shows who is online and what they play. Get your key from "
                  "Steam (any domain name, e.g. localhost) and paste it here. It is only sent to Steam.", key,
                  wide=True, holder=_row(key, button("Get a key", "external", "ghost", tooltip=KEY_PAGE,
                                                     on_click=lambda: open_url(KEY_PAGE)),
                                         button("Check", "refresh", "ghost", on_click=self._check_friends)))
        self.friends_info = label("", "small", wrap=True)
        self.rows["steam_web_api_key"].layout().addWidget(self.friends_info)
        self.friends_info.hide()

    def _check_friends(self) -> None:
        if self._loading:
            return
        self.friends_info.show()
        self.friends_info.setText("Asking Steam…")

        def got(d: dict) -> None:
            fr = d.get("friends") or []
            if d.get("live"):
                online = sum(1 for x in fr if x.get("state") not in ("offline", "unknown"))
                text = f"Working: {len(fr)} friends, {online} online now."
                if d.get("private"):
                    text += " (Your friends list is private on Steam: the friends Steam keeps here are used.)"
            else:
                text = d.get("error") or "No live status."
            self.friends_info.setText(text)

        self.bridge.call(self.bridge.core.friends.load(True), got,
                         lambda e: self.friends_info.setText(str(e)), owner=self)

    # ----------------------------------------------------------- app updates
    def _save_repo(self) -> None:
        def done(repo: str) -> None:
            self.repo_edit.setText(repo)
            self.actions.toasts.show("Saved", f"Updates come from github.com/{repo}.", "success")
            self._check_app_update()
        self.bridge.call(self.bridge.core.app_updates.set_repo(self.repo_edit.text()), done,
                         lambda e: self.actions.fail("GitHub repository", e), owner=self)

    def _app_status(self, st: dict) -> None:
        self._app_update = st
        if not self.repo_edit.hasFocus():
            self.repo_edit.setText(st.get("repo") or "")
        latest = st.get("latest") or {}
        platform = "Windows" if IS_WINDOWS else "Linux"
        lines = [f"You have version {st.get('current')} for {platform}."]
        if latest:
            if latest.get("no_release"):
                lines.append("No version has been published yet.")
            elif latest.get("newer"):
                lines.append(f"Version {latest['version']} is available"
                             + (f" (published {str(latest.get('published') or '')[:10]})." if latest.get("published")
                                else "."))
            else:
                lines.append("That is the newest version.")
            if st.get("last_check"):
                lines.append(f"Checked {relative_time(st['last_check'])}.")
        if not st.get("packaged"):
            lines.append("This copy runs from source code, so it cannot replace itself — use git, or a packaged "
                         "build.")
        elif IS_WINDOWS:
            lines.append("To update, download EZGameDownloader-windows-x64.exe from the release page.")
        elif not st.get("can_install"):
            lines.append("Download the update from the release page.")
        self.app_update_info.setText(" ".join(lines))
        self._version_status(st)
        newer = bool(latest.get("newer"))
        self.app_get_btn.setVisible(newer and bool(st.get("can_install")) and not st.get("staged"))
        self.app_install_btn.setVisible(bool(st.get("staged")) and bool(st.get("can_install")))
        self.app_page_btn.setVisible(bool(latest.get("page")))

    def _version_status(self, st: dict) -> None:
        """The short page's one line and one button: whatever comes next."""
        latest = st.get("latest") or {}
        text, ic, note = "Check for updates", "refresh", f"You have version {st.get('current')}."
        if latest.get("newer"):
            note = f"Version {latest['version']} is out. You have {st.get('current')}."
            if st.get("staged") and st.get("can_install"):
                text, ic, note = "Restart and update", "update", f"Version {latest['version']} is ready to install."
            elif st.get("can_install"):
                text, ic = "Download update", "download"
            elif latest.get("page"):
                text, ic = "Get it", "external"
        elif latest and not latest.get("no_release"):
            note = f"You have version {st.get('current')}, the newest one."
        self.version_row.set_text(note)
        self.version_btn.setText(text)
        self.version_btn.setProperty("variant", "primary" if latest.get("newer") else None)
        self.version_btn.setIcon(icon(ic, "#ffffff" if latest.get("newer") else theme.CURRENT.text, 17, 4))
        self.version_btn.style().unpolish(self.version_btn)
        self.version_btn.style().polish(self.version_btn)

    def app_update_event(self, name: str, payload) -> None:
        if name == "app_update":
            self.bridge.call(self.bridge.core.app_updates.status(), self._app_status, owner=self)
            return
        st = (payload or {}).get("status")
        if st == "downloading":
            total = payload.get("total") or 0
            self.app_update_bar.show()
            self.app_update_bar.setValue(int(1000 * payload["received"] / total) if total else 0)
            self.app_update_info.setText(f"Downloading the update… {format_bytes(payload['received'])}"
                                         + (f" of {format_bytes(total)}" if total else ""))
            self.version_row.set_text(self.app_update_info.text())
        elif st == "unpacking":
            self.app_update_bar.setValue(1000)
            self.app_update_info.setText("Checking the new version (SHA-256 verified) and unpacking it…")
        elif st in ("ready", "failed"):
            self.app_update_bar.hide()
            self.bridge.call(self.bridge.core.app_updates.status(), self._app_status, owner=self)

    def _check_app_update(self) -> None:
        self.app_check_btn.setEnabled(False)
        self.version_btn.setEnabled(False)

        def done(info: dict) -> None:
            self.app_check_btn.setEnabled(True)
            self.version_btn.setEnabled(True)
            self.actions.toasts.show("App update", f"Version {info['version']} is available." if info["newer"] else
                                     f"You have the newest version ({info['current']})."
                                     + (" No newer version has been published yet." if info.get("no_release") else ""),
                                     "success" if info["newer"] else "info")
            self.bridge.call(self.bridge.core.app_updates.status(), self._app_status, owner=self)

        def failed(e) -> None:
            self.app_check_btn.setEnabled(True)
            self.version_btn.setEnabled(True)
            self.actions.fail("Could not check for an app update", e)
        self.bridge.call(self.bridge.core.app_updates.check(True), done, failed, owner=self)

    def _download_app_update(self) -> None:
        self.app_get_btn.setEnabled(False)
        self.version_btn.setEnabled(False)

        def done(info: dict) -> None:
            self.app_get_btn.setEnabled(True)
            self.version_btn.setEnabled(True)
            self.actions.toasts.show("Update ready", f"Version {info['version']} is downloaded and verified. Press "
                                     "“Restart and update”.", "success")
            self.bridge.call(self.bridge.core.app_updates.status(), self._app_status, owner=self)

        def failed(e) -> None:
            self.app_get_btn.setEnabled(True)
            self.version_btn.setEnabled(True)
            self.app_update_bar.hide()
            self.actions.fail("Could not download the update", e)
        self.bridge.call(self.bridge.core.app_updates.download(), done, failed, owner=self)

    def _install_app_update(self) -> None:
        import sys
        r = QMessageBox.question(self, "Restart and update",
                                 "The app closes, swaps in the new version and starts again. Downloads pause and "
                                 "resume after the restart. Continue?")
        if r != QMessageBox.Yes:
            return

        def go(_r) -> None:
            win = self.window()
            if hasattr(win, "force_quit"):
                win.force_quit()
        self.bridge.call(self.bridge.core.app_updates.install(sys.argv[1:]), go,
                         lambda e: self.actions.fail("Could not install the update", e), owner=self)

    def _open_release_page(self) -> None:
        from ezgd.ui.dialogs.misc import open_url
        page = (self._app_update.get("latest") or {}).get("page")
        if page:
            open_url(page)

    def _pdb_status(self, st: dict) -> None:
        if st.get("available"):
            self.pdb_info.setText(f"ProtonDB: {st['reports']:,} reports for {st['games']:,} games "
                                  f"({st.get('source', '').replace('reports_', '').replace('.tar.gz', '')}). "
                                  "Data from ProtonDB.com (ODbL).")
        else:
            self.pdb_info.setText("ProtonDB data not downloaded yet — it is fetched in the background, or press "
                                  "Update now.")

    def _update_pdb(self) -> None:
        self.pdb_btn.setEnabled(False)
        self.pdb_btn.setText("Downloading…")

        def done(st: dict) -> None:
            self.pdb_btn.setEnabled(True)
            self.pdb_btn.setText("Update now")
            self._pdb_status(st)
            self.actions.toasts.show("ProtonDB data " + ("updated" if st.get("result") == "updated" else "is up to date"),
                                     f"{st.get('reports', 0):,} reports.", "success")
        self.bridge.call(self.bridge.core.update_protondb(), done,
                         lambda e: (self.pdb_btn.setEnabled(True), self.pdb_btn.setText("Update now"),
                                    self.actions.fail("ProtonDB", e)), owner=self)

    def _ge_status(self, st: dict) -> None:
        have = st.get("newest_installed")
        if st.get("newer_available"):
            self.ge_info.set_text(f"{st['latest']} is available ({format_bytes(st['size'])})"
                                 + (f"; you have {have}." if have else "; none installed yet."))
            self.ge_btn.setEnabled(True)
            self.ge_btn.setText(f"Install {st['latest']}")
        elif st.get("latest"):
            self.ge_info.set_text(f"Up to date: {have or st['latest']}.")
        else:
            self.ge_info.set_text("Could not check GitHub for GE-Proton (offline?).")

    def ez_proton_progress(self, progress) -> None:
        if self.ez_busy:
            self.ez_btn.setText("Building…" if progress == "building" else f"Downloading {progress}%")

    def _import_ez(self) -> None:
        file, _ = QFileDialog.getOpenFileName(self, "Import a signed EZ-Proton fix pack", str(Path.home()),
                                              "EZ-Proton fixes (*.json)")
        if file:
            self.bridge.call(self.bridge.core.import_ez_fixes(file),
                             lambda n: self.actions.toasts.show("EZ-Proton updated",
                                 f"{n} game profiles available for matching versions.", "success"),
                             lambda e: self.actions.fail("EZ-Proton fixes", e), owner=self)

    def _install_ez(self) -> None:
        self.ez_busy = True
        self.ez_btn.setEnabled(False)
        self.ez_btn.setText("Downloading…")

        def done(name: str) -> None:
            self.ez_busy = False
            self.ez_btn.setText("Installed")
            self.actions.toasts.show(f"{name} installed", "Choose it per game in Properties.", "success")
            self.bridge.call(self.bridge.core.library_environment(), self._env, owner=self)

        def failed(err) -> None:
            self.ez_busy = False
            self.ez_btn.setText("Try again")
            self.ez_btn.setEnabled(True)
            self.actions.fail("EZ-Proton", err)

        self.bridge.call(self.bridge.core.install_ez_proton(), done, failed, owner=self)

    def _install_ge(self) -> None:
        self.ge_btn.setEnabled(False)
        self.ge_btn.setText("Downloading…")
        self.bridge.call(self.bridge.core.install_ge_proton(),
                         lambda name: (self.actions.toasts.show(f"{name} installed", "Choose it per game in "
                                                                "Properties, or let Diagnose test it.", "success"),
                                       self.bridge.call(self.bridge.core.ge_proton_status(), self._ge_status,
                                                        owner=self)),
                         lambda e: (self.ge_btn.setEnabled(True), self.actions.fail("GE-Proton", e)), owner=self)

    def _crowd_status(self, st: dict) -> None:
        if not st.get("server"):
            self.share_info.setText("Everyone's knowledge: not available in this version yet.")
        elif not st.get("on"):
            self.share_info.setText("Everyone's knowledge: off — nothing is sent or used.")
        else:
            when = relative_time(st["updated"]) if st.get("updated") else "not yet"
            self.share_info.setText(f"Everyone's knowledge: {st.get('entries', 0):,} fixes · updated {when}")

    def _adblock_status(self, st: dict) -> None:
        when = lambda ts: relative_time(ts) if ts else "never"          # noqa: E731
        text = f"Ad blocklist: {st.get('count', 0):,} domains · list from {(st.get('date') or 'unknown')[:17]} · " \
               f"{'downloaded update' if st.get('source') == 'downloaded' else 'bundled with the app'} · " \
               f"checked {when(st.get('checked_at'))}"
        if st.get("filters_available"):
            text += (f"\nFilter lists: {st.get('filter_rules', 0):,} rules from {st.get('filter_lists', 0)} lists "
                     "(EasyList, EasyPrivacy, uBlock filters/badware/unbreak, Peter Lowe) — ads, pop-ups and "
                     "page elements")
        if st.get("last_error"):
            text += f" · last check failed: {st['last_error']}"
        self.adblock_info.setText(text)

    def _update_adblock(self) -> None:
        self.adblock_btn.setEnabled(False)
        self.adblock_btn.setText("Checking…")

        def done(st: dict) -> None:
            self.adblock_btn.setEnabled(True)
            self.adblock_btn.setText("Update now")
            self._adblock_status(st)
            self.actions.toasts.show("Ad blocklist " + ("updated" if st.get("result") == "updated" else "is up to date"),
                                     f"{st.get('count', 0):,} domains · {st.get('filter_rules', 0):,} filter rules.",
                                     "success")

        def failed(err: BaseException) -> None:
            self.adblock_btn.setEnabled(True)
            self.adblock_btn.setText("Update now")
            self.actions.fail("Ad blocklist", err)
            self.bridge.call(self.bridge.core.get_adblock_status(), self._adblock_status, owner=self)
        self.bridge.call(self.bridge.core.update_adblock(), done, failed, owner=self)

    def _system_check(self) -> None:
        from ezgd.ui.dialogs.system import SystemCheckDialog
        SystemCheckDialog(self.actions, self).exec()
        self.refresh_info()

    def _system(self, st: dict) -> None:
        missing = [t["name"] + (" (highly recommended)" if t["importance"] == "highly_recommended" else "")
                   for t in st["tools"] if not t["installed"] and not t.get("bundled")]
        bundled = [t["name"] for t in st["tools"] if t.get("bundled")]
        text = "All tools are installed." if not missing and not bundled else \
            "Everything needed is there." if not missing else f"Missing: {', '.join(missing)}."
        if bundled:                      # (not "installed": the app's own copy does it — UnRAR is not on the system)
            text += f" {', '.join(bundled)}: the app's own 7-Zip (nothing installed)."
        self.system_label.setText(text)
        self.system_row.set_text(text)

    def refresh_info(self) -> None:
        self.bridge.call(self.bridge.core.system_status(), self._system, owner=self)
        self.bridge.call(self.bridge.core.cache_stats(), self._cache_stats, owner=self)
        self.bridge.call(self.bridge.core.list_backups(), self._backups, owner=self)
        self.bridge.call(self.bridge.core.library_environment(), self._env, owner=self)
        self.bridge.call(self.bridge.core.get_adblock_status(), self._adblock_status, owner=self)
        if not IS_WINDOWS:
            self.bridge.call(self.bridge.core.protondb_status(), self._pdb_status, owner=self)

    def _cache_stats(self, st: dict) -> None:
        self.cache_label.set_text(f"{st['games']} cached games · page cache {format_bytes(st['http_cache_bytes'])} · "
                                 f"covers {format_bytes(st['cover_bytes'])}")

    def _backups(self, backups: list[dict]) -> None:
        if backups:
            latest = backups[0]
            self.backup_label.setText(f"{len(backups)} backup(s) · latest {Path(latest['path']).name} "
                                      f"({relative_time(latest['mtime'])})")
        else:
            self.backup_label.setText("No backups yet.")

    def _env(self, env: dict) -> None:
        parts = []
        parts.append(f"Steam: {env['steam_root']}" if env.get("steam_root") else "Steam: not found")
        if env.get("linux"):
            if ez_proton.supported() and not self.ez_busy:
                installed = ez_proton.NAME in env.get("protons", [])
                self.ez_btn.setEnabled(not installed)
                self.ez_btn.setText("Installed" if installed else "Install EZ-Proton")
            parts.append("Proton: " + (", ".join(env["protons"]) if env.get("protons") else "none found"))
            parts.append("Wine: " + ("installed" if env.get("wine") else "not installed"))
        self.env_label.setText(" · ".join(parts))

    # ---------------------------------------------------------- your sites
    def load_custom_sources(self, sources: list[dict]) -> None:
        from ezgd.ui.widgets.common import clear_layout
        clear_layout(self.custom_holder)
        for sid in [k for k in self.source_checks if k.startswith("site:")]:
            self.source_checks.pop(sid)
        custom = [s for s in sources if s.get("custom")]
        if not custom:
            self.custom_holder.addWidget(label("None yet.", "small"))
            return
        enabled = self.actions.settings.get("sources_enabled", {})
        for s in custom:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            c = Switch(s["name"])
            c.setChecked(bool(enabled.get(s["id"], True)))
            c.toggled.connect(self._sources_changed)
            self.source_checks[s["id"]] = c
            row.addWidget(label(f"{s['name']} ({s['homepage'].split('://', 1)[-1]})"), 1)
            d = s.get("details") or {}
            if d.get("posts_checked"):
                row.addWidget(label(f"{d.get('posts_with_downloads')}/{d.get('posts_checked')} posts with downloads "
                                    "when added", "small"))
            row.addWidget(button("Remove", "trash", "ghost", on_click=lambda sid=s["id"], n=s["name"]:
                                 self._remove_site(sid, n)))
            row.addWidget(c)
            w = QWidget()
            w.setLayout(row)
            self.custom_holder.addWidget(w)

    def _add_site(self) -> None:
        from ezgd.ui.dialogs.add_site import open_add_site
        r = open_add_site(self.actions, self)
        if r:
            self.actions.toasts.show(f"{r['name']} added", "Its games now appear in All Games and search.", "success")

    def _remove_site(self, sid: str, name: str) -> None:
        if QMessageBox.question(self, "Remove site", f"Remove {name} from your sources? Games already in your "
                                "Library stay there.") != QMessageBox.Yes:
            return
        self.bridge.call(self.bridge.core.remove_custom_source(sid),
                         lambda _r: self.actions.toasts.show(f"{name} removed", kind="success"),
                         lambda e: self.actions.fail("Could not remove the site", e), owner=self)

    # -------------------------------------------------------------- actions
    def _cleanup(self) -> None:
        core = self.actions.bridge.core

        def got(r: dict) -> None:
            if not r["items"]:
                self.actions.toasts.show("Nothing to clean up", "No archives of extracted games are left in the "
                                         "app's folders.", "success")
                return
            names = "\n".join(f"• {i['game']}: {Path(i['archive']).name}"
                              + (f" (+{len(i['files']) - 1} parts)" if len(i["files"]) > 1 else "")
                              + f" — {format_bytes(i['size'])}" for i in r["items"][:15])
            more = f"\n… and {len(r['items']) - 15} more" if len(r["items"]) > 15 else ""
            if QMessageBox.question(self, "Delete archives",
                                    f"These archives were extracted successfully; the games do not need them any "
                                    f"more:\n\n{names}{more}\n\nDelete them and free "
                                    f"{format_bytes(r['size'])}?") != QMessageBox.Yes:
                return
            self.actions.bridge.call(core.delete_leftover_archives(),
                                     lambda d: self.actions.toasts.show(
                                         "Archives deleted", f"{d['files']} file(s), {format_bytes(d['freed'])} "
                                         "freed.", "success"),
                                     lambda e: self.actions.fail("Could not delete the archives", e), owner=self)
        self.actions.bridge.call(core.leftover_archives(), got,
                                 lambda e: self.actions.fail("Could not list the archives", e), owner=self)

    def _sources_changed(self, _v: bool) -> None:
        if self._loading:
            return
        # (over what is set: a site that is not listed here yet keeps its own switch)
        self._save("sources_enabled", {**(self._shown.get("sources_enabled") or {}),
                                       **{sid: c.isChecked() for sid, c in self.source_checks.items()}})

    def _pick_tool(self, edit: QLineEdit) -> None:
        f, _ = QFileDialog.getOpenFileName(self, "Choose unrar or 7z executable", str(Path.home()))
        if f:
            edit.setText(f)
            self._save_new("unrar_tool", f)

    def _remove_steam_shortcuts(self) -> None:
        r = QMessageBox.question(self, "Remove from Steam",
                                 "Remove every game this app added to Steam? Your other Steam games and shortcuts are "
                                 "not touched. If Steam is open it is closed first (it rewrites its list on exit).")
        if r != QMessageBox.Yes:
            return
        self.bridge.call(self.bridge.core.library_call("remove_steam_shortcuts", True),
                         lambda n: self.actions.toasts.show("Removed from Steam", f"{n} game(s) taken out of Steam. "
                                                            "Start Steam again when you like.", "success"),
                         lambda e: self.actions.fail("Remove from Steam", e))

    def _crash_reports(self) -> None:
        from ezgd.core import crashreport
        from ezgd.ui.dialogs.crash import show_report
        reports = crashreport.latest_reports(self.paths.logs)
        if not reports:
            QMessageBox.information(self, "Crash reports", "No crashes have been recorded. 🎉")
            return
        items = [crashreport.load_report(p) for p in reports]
        if len(items) == 1:
            show_report(items[0], self)
            return
        names = [f"{r.path.stem[6:21].replace('-', ' ', 1)} — {r.code} — {r.summary[:70]}" for r in items]
        choice, ok = QInputDialog.getItem(self, "Crash reports", "Newest first:", names, 0, False)
        if ok:
            show_report(items[names.index(choice)], self)

    def _clear_cache(self) -> None:
        r = QMessageBox.question(self, "Clear cache", "Delete cached web pages and cover images? Your library, "
                                                      "downloads and settings are kept.")
        if r == QMessageBox.Yes:
            self.bridge.call(self.bridge.core.clear_cache(), lambda _r: (self.actions.toasts.show("Cache cleared",
                                                                                                    kind="success"),
                                                                         self.refresh_info()))

    def _events(self) -> None:
        self.bridge.call(self.bridge.core.recent_events(), lambda ev: EventsDialog(ev, self).exec(), owner=self)

    def _backup(self) -> None:
        self.bridge.call(self.bridge.core.backup_database(),
                         lambda p: (self.actions.toasts.show("Database backed up", p, "success"), self.refresh_info()),
                         lambda e: self.actions.fail("Backup failed", e))

    def _restore(self) -> None:
        f, _ = QFileDialog.getOpenFileName(self, "Choose a backup", str(self.paths.backups),
                                           "SQLite backups (*.sqlite3)")
        if not f:
            return
        r = QMessageBox.warning(self, "Restore database",
                                "Restoring replaces the current settings, catalog cache, download list and library "
                                "with the backup. Downloads are stopped and the app will close; start it again "
                                "afterwards. The current database is backed up first.\n\nContinue?",
                                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
        if r != QMessageBox.Yes:
            return

        def done(_):
            QMessageBox.information(self, "Restore complete", "The backup was restored. The app will now close.")
            self.window().force_quit()
        self.bridge.call(self.bridge.core.restore_database(f), done, lambda e: self.actions.fail("Restore failed", e))
