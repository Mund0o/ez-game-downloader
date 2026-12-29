"""Couch mode: a full-screen, controller-friendly app in the style of SteamOS's game mode.

* Takes over the whole screen (the main window is hidden while it is open).
* Controller (any Linux game controller), keyboard (arrows, Enter, Esc) and mouse all work.
* Home: the focused game's artwork fills the screen, with a big Play button and a shelf of your games.
  Library: every game in a grid, with a menu for everything the desktop Library does (install, choose the game
  file, update, saves, fix, uninstall). Store: browse and search every site, game pages and downloads.
  Wishlist, Downloads (pause, resume, cancel) and Settings — nothing needs the desktop window.
* The big ✕ in the top-right corner leaves couch mode. If a game started from couch mode is still running it asks
  first, then closes that game completely (and checks it is really gone) before couch mode closes and the normal
  window comes back.

The window is here: input, pages, one frame, opening and closing. Everything else is a part with a file of its own
(part.py), and each full-screen page has one too (page.py).

Everything is painted by this one widget (no desktop dialogs), so nothing can end up hidden behind it. The only
exceptions are windows that need a mouse anyway (the in-app browser, a repack's installer): couch mode steps aside
for them and comes back when they close.
"""

from __future__ import annotations

import logging
import os
import time

from PySide6.QtCore import QPointF, QRect, QRectF, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPixmap, QRegion
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import QApplication, QWidget

from ezgd.ui import gcguard, theme
from ezgd.ui.couch.backdrop import Backdrop
from ezgd.ui.couch.covers import Covers
from ezgd.ui.couch.downloads_tab import DownloadsTab
from ezgd.ui.couch.frames import Frames
from ezgd.ui.couch.game_menu import GameMenu
from ezgd.ui.couch.game_page import GamePage
from ezgd.ui.couch.game_settings import GameSettingsPage
from ezgd.ui.couch.game_setup import GameSetupPage
from ezgd.ui.couch.game_state import is_ready, state_text
from ezgd.ui.couch.home_tab import HomeTab
from ezgd.ui.couch.in_front import InFront
from ezgd.ui.couch.installing import Installing
from ezgd.ui.couch.keyboard import Keyboard
from ezgd.ui.couch.library_tab import LibraryTab
from ezgd.ui.couch.menus import Menus
from ezgd.ui.couch.overlay import Overlay
from ezgd.ui.couch.pad_games import PadGames
from ezgd.ui.couch.pad_input import PadInput
from ezgd.ui.couch.page import Page
from ezgd.ui.couch.part import CouchPart
from ezgd.ui.couch.pictures import Images
from ezgd.ui.couch.placing import Placing
from ezgd.ui.couch.playing import Playing
from ezgd.ui.couch.prompts import FAMILY_NAMES, Prompts
from ezgd.ui.couch.repairing import Repairing
from ezgd.ui.couch.settings import SettingsPage
from ezgd.ui.couch.store import StorePage
from ezgd.ui.couch.tiles import Tiles
from ezgd.ui.couch.toasts import CouchToasts, ToastView
from ezgd.ui.couch.top_bar import TopBar
from ezgd.ui.couch.wishlist import WishlistPage
from ezgd.ui.couch.words import (T_DOWNLOADS, T_FRIENDS, T_HOME, T_LIBRARY, T_SETTINGS, T_STORE,
                                 T_WISHLIST, TABS, X_INDEX)
from ezgd.ui.couch_intro import CouchIntro
from ezgd.ui.gamepad import Gamepads
from ezgd.ui.window_control import OwnAppId, WindowControl

log = logging.getLogger(__name__)


class _Couch(OwnAppId):
    """Couch mode itself — drawn by one of the two windows below (the GPU one by default)."""
    app_id_role = "couch"                 # its own app to the desktop (see OwnAppId)

    def __init__(self, actions, entries: list, running: set[int]):
        super().__init__(None, Qt.Window)
        self.actions = actions
        self.bridge = actions.bridge
        self.setWindowTitle("EZ Games — Couch mode")
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.ArrowCursor)
        self.setMinimumSize(800, 500)
        self.setAttribute(Qt.WA_OpaquePaintEvent)          # every frame paints everything (see the frame pump)
        self.reduce_motion = bool(actions.settings.get("reduce_motion"))
        self.wc = WindowControl(self, "Couch mode")         # keep above other windows, take the focus back
        # its parts, each with a job of its own (see part.py)
        self.covers = Covers(self)
        self.pad_games = PadGames(self)
        self.placing = Placing(self)
        self.frames = Frames(self)
        self.pad_input = PadInput(self)
        self.in_front = InFront(self)
        self.playing = Playing(self)
        self.game_menu = GameMenu(self)
        self.installing = Installing(self)
        self.repairing = Repairing(self)
        self.downloads_tab = DownloadsTab(self)
        self.home_tab = HomeTab(self)
        self.library_tab = LibraryTab(self)
        self.top_bar = TopBar(self)
        self.prompts = Prompts(self)
        self.tiles = Tiles(self)
        self.backdrop = Backdrop(self)
        self.menus = Menus(self)
        self.toast_view = ToastView(self)
        self.parts = self.findChildren(CouchPart, options=Qt.FindDirectChildrenOnly)
        self.images = Images(self)
        self.entries: list = []
        self.running: set[int] = set(running)
        self.suspended: set[int] = set()         # running games frozen from the quick menu (continue where they were)
        self.quick = None                        # the quick menu (couch_quick.QuickMenu), made when first opened
        self._wheel = None                       # the mouse wheel in steps (wheel_steps.WheelSteps), made when used
        self.background = False                  # made only for the quick menu over a desktop-started game: never
        self.tab = T_HOME
        self.zone = "main"                        # top | buttons | main
        self.top_index = 0
        self.button_index = 0
        self.index = {T_HOME: 0, T_LIBRARY: 0, T_DOWNLOADS: 0}    # focused item per built-in tab
        self.pages: dict[int, Page] = {}
        self.stack: list[Page] = []               # pages opened over the current tab (a game's page)
        self.keyboard: Keyboard | None = None
        self.overlay: Overlay | None = None
        self._exiting = False
        self._hit: list[tuple[QRectF, str, int]] = []
        self._scroll = {0: 0.0, 1: 0.0}           # animated: shelf x offset (Home), grid y offset (Library)
        self._scroll_target = {0: 0.0, 1: 0.0}
        self._fonts: dict[tuple, QFont] = {}
        self._paint_failed = False
        self.toasts = CouchToasts(self)
        self.toasts.reduce_motion = self.reduce_motion
        self._clock = QTimer(self)
        self._clock.setInterval(15_000)
        self._clock.timeout.connect(lambda: self.top_bar.repaint())      # (the clock: only the top bar)
        self._clock.start()
        from ezgd.ui.couch_friends import FriendsPage
        self.pages = {T_STORE: StorePage(self), T_WISHLIST: WishlistPage(self), T_FRIENDS: FriendsPage(self),
                      T_SETTINGS: SettingsPage(self)}
        from ezgd.ui.couch_sounds import CouchSounds
        self.sounds = CouchSounds(self, lambda: bool(self.actions.settings.get("couch_sounds", True)),
                                  lambda: int(self.actions.settings.get("couch_sounds_volume", 15)) / 100)
        self._opened = False
        self.intro: CouchIntro | None = None      # the intro video while it plays (couch_intro.py)
        self.pads = Gamepads(self)
        self.pad_family = ""                      # button prompts: the controller used last ("" = keyboard)
        self.browser = None                       # the in-app browser, driven by the controller (couch_browser)
        self.pads.action.connect(self.pad_input.pressed)
        self.pads.button.connect(self.pad_input.button)
        self.pads.home_held.connect(self.in_front.home_held)
        from ezgd.ui import ratings
        self._ratings = ratings.store(self.bridge)
        self._ratings.changed.connect(self._ratings_changed)
        self.pads.devices_changed.connect(self.pad_input.changed)
        self.pads.family_changed.connect(self.pad_input.family_changed)
        self.pads.start()
        self.pad_family = self.pads.family
        self.set_entries(entries)

    def set_entries(self, entries: list) -> None:
        """Library entries, most recently played first (Home) — the focused game stays focused."""
        cur = self._focused_entry()
        shown = [e for e in entries if not e.hidden]          # hidden in the Library: not in couch mode either
        self.entries = sorted(shown, key=lambda e: (-(e.last_played_at or 0), -(e.added_at or 0), e.title.casefold()))
        self.library_tab.sort()
        if cur is not None:
            for tab in (T_HOME, T_LIBRARY):
                items = self._items(tab)
                pos = next((i for i, e in enumerate(items) if e.id == cur.id), None)
                if pos is not None:
                    self.index[tab] = pos
        for tab in (T_HOME, T_LIBRARY):
            n = len(self._items(tab))
            self.index[tab] = max(0, min(self.index[tab], n - 1))
        self.covers.load([e.steam_app_id for e in entries if e.steam_app_id])
        by_id_all = {e.id: e for e in entries}
        for page in self.stack:                       # an open Game settings page shows the game as it is now
            e_old = getattr(page, "e", None)
            if hasattr(page, "fixes") and e_old is not None and e_old.id in by_id_all:
                page.e = by_id_all[e_old.id]
                page._build()
        if self.installing.started:                          # a repack installer we stepped aside for has finished
            by_id = {e.id: e for e in self.entries}
            done = {i for i in self.installing.started if (by_id.get(i) is None or
                                                           (by_id[i].setup or {}).get("state") != "installing")}
            self.installing.started -= done
            if done and not self.installing.started:
                self.in_front.come_back_from("installer")
                for i in done:
                    e = by_id.get(i)
                    if e is not None and self.ready(e):
                        self.toasts.show("Installed", f"{e.title} is ready to play.", "success")
        self.backdrop.refresh()
        self.update()

    def _items(self, tab: int | None = None) -> list:
        tab = self.tab if tab is None else tab
        if tab == T_HOME:
            return self.entries
        if tab == T_LIBRARY:
            return self.library_tab.games                 # (sorted once per change, not on every frame)
        return []

    def _focused_entry(self):
        if self.tab not in (T_HOME, T_LIBRARY) or self.stack:
            return None
        items = self._items()
        i = self.index.get(self.tab, 0)
        return items[i] if 0 <= i < len(items) else None

    def ready(self, e) -> bool:
        return is_ready(e)

    def state_text(self, e) -> str:
        return state_text(e, self.running, self.suspended, self.installing.extraction)

    def wishlist_changed(self) -> None:
        page = self.pages.get(T_WISHLIST)
        if page is not None and self.tab == T_WISHLIST and not self.stack:
            page.reload()

    def go_to(self, tab: int, entry_id: int | None = None) -> None:
        """Show a tab (from a message's button); with ``entry_id`` the Library focuses that game."""
        self.overlay = None
        self.keyboard = None
        self._switch_tab(tab, force=True)
        if entry_id is not None and tab in (T_HOME, T_LIBRARY):
            items = self._items(tab)
            pos = next((i for i, e in enumerate(items) if e.id == entry_id), None)
            if pos is not None:
                self._move(pos)
        self.in_front.come_back()
        self.update()

    def open(self, screen=None) -> None:
        self.placing.target_screen = screen or QApplication.primaryScreen()
        self.placing.target_name = self.placing.target_screen.name() if self.placing.target_screen is not None else ""
        self.placing.move_tries.clear()
        self.placing.size_tries = 0
        if not self.background:
            from ezgd.ui.display_trace import DisplayTrace
            DisplayTrace(self).start()               # the compositor's answers, in the log (display_trace)
            if self.actions.settings.get("keep_awake", True):     # a controller is not activity to the desktop
                from ezgd.platform import awake
                awake.shared().hold("couch", "Couch mode is open")
        self.placing.place(self, self.wc)
        screen = self.screen() or self.placing.live_target()
        self.raise_()
        self.activateWindow()
        self.setFocus(Qt.ActiveWindowFocusReason)
        handle = self.windowHandle()
        if handle is not None:
            handle.screenChanged.connect(self.placing.screen_changed)
        if screen is not None:
            screen.geometryChanged.connect(lambda _g: self.placing.fit())
        self.frames.set_pace(screen)
        # kept above (Steam's pop-ups) and given the keyboard. (A friend's couch mode shrank to the desktop window's
        # size right after this, and again a second later: a window-memory script handing it the desktop window's
        # place — fixed by couch mode's own app id, see OwnAppId; nothing here fights it any more.)
        QTimer.singleShot(150, self, lambda: (self.wc.keep_above(True), self.wc.activate()) if not self._exiting
                          else None)
        QTimer.singleShot(450, self, self.placing.fit)    # the window manager has placed it: check it fills it
        first = not self._opened
        self._opened = True
        st = self.actions.settings
        if first and st.get("couch_intro", True):
            intro = CouchIntro(self, sound=bool(st.get("couch_intro_sound", True)),
                               volume=int(st.get("couch_intro_volume", 17)) / 100)
            if intro.start():
                self.intro = intro
                intro.finished.connect(self._intro_over)
                return
        if first:
            self._welcome()

    def _intro_over(self) -> None:
        self.intro = None
        if self._opened and not self._exiting:
            self._welcome()

    def _welcome(self) -> None:
        if not self.entries:
            self.toasts.show("Your library is empty", "Find a game in the Store tab — it appears here once it is "
                                                      "downloaded.")
        n = self.pads.names()
        self.toasts.show("Couch mode", (f"{FAMILY_NAMES.get(self.pad_family, 'Controller')} ready." if n else
                                        "Connect a controller, or use the arrow keys or the mouse.")
                         + " The ✕ in the top-right corner leaves couch mode.")

    def _skip_intro(self) -> bool:
        """Input while the intro plays only skips it."""
        if self.intro is not None and self.intro.active:
            self.intro.skip()
            return True
        return False

    def update(self, *args) -> None:                    # noqa: D401 — every repaint goes through the frame pump
        if args:
            self._request(*args)
            return
        self.frames.dirty = True
        if not self.frames.pump.isActive():
            self._request()

    def focusNextPrevChild(self, _next: bool) -> bool:        # noqa: N802 — Tab switches tabs here
        return False

    def changeEvent(self, e) -> None:                         # noqa: N802
        super().changeEvent(e)
        if e.type() != e.Type.ActivationChange or self._exiting:
            return
        if self.isActiveWindow():
            self.in_front.idle_away.stop()
            self.in_front.refocus.stop()
            if not self.frames.pump.isActive() and self.frames.pump.interval() > 0 and \
                    self.actions.settings.get("couch_steady_frames", True):
                self.frames.pump.start()                      # (stopped while out of sight: _pump_tick)
            if not self.in_front.playing_here():
                self.wc.keep_above(True)
            self.update()
            return
        if self.playing.launching and not self.in_front.playing_here():
            self.in_front.refocus.start()                       # Steam's pop-ups while the game starts: stay in front
        elif self.in_front.playing_here():
            self.in_front.step_aside()                          # the game has the focus now: make room right away
        elif self.isVisible() and not self.isMinimized():
            self.in_front.idle_away.start()                     # tabbed out by the user (or a window they opened)
            if not self.in_front.away and not (self.browser is not None and self.browser.active) and \
                    not (self.quick is not None and self.quick.isVisible()):
                QTimer.singleShot(400, self, self.in_front.check_big_picture)

    def resizeEvent(self, e) -> None:                         # noqa: N802
        super().resizeEvent(e)
        self._drop_caches()

    def _drop_caches(self) -> None:
        """Everything drawn ahead (tiles, layers, text) goes: the size, the scale or the colours changed."""
        self.images.clear()
        self._fonts.clear()
        for part in self.parts:
            part.drop_caches()

    def keyPressEvent(self, e) -> None:                       # noqa: N802 (Qt API)
        k = e.key()
        if not e.isAutoRepeat() and k not in (Qt.Key_Alt, Qt.Key_Meta, Qt.Key_Super_L, Qt.Key_Super_R) \
                and self._skip_intro():
            return
        steam = self.pad_input.key_action(k)  # a Steam controller's button, sent by Steam as a key
        if self.keyboard is not None:                         # typing into the on-screen keyboard
            try:
                before = self._focus_key()
                done = self.keyboard.key(k, e.text(), steam, self.pad_input.keys_from_a_pad(), e.isAutoRepeat(),
                                         e.modifiers())
                if done:
                    self._sound(done, before)
            except Exception:
                log.exception("couch mode: typing failed")
            self.update()
            return
        name = {Qt.Key_Up: "up", Qt.Key_Down: "down", Qt.Key_Left: "left", Qt.Key_Right: "right",
                Qt.Key_Return: "a", Qt.Key_Enter: "a", Qt.Key_Space: "a", Qt.Key_Escape: "b",
                Qt.Key_Backspace: "b", Qt.Key_Menu: "x", Qt.Key_PageUp: "lt",
                Qt.Key_PageDown: "rt", Qt.Key_Tab: "rb", Qt.Key_Backtab: "lb", Qt.Key_Home: "home",
                Qt.Key_Slash: "select"}.get(k)
        if e.isAutoRepeat() and (steam or name) in ("a", "b", "home", "start", "select", "x", "lb", "rb"):
            return  # A held Steam desktop key must not confirm the menu it just opened.
        if steam is not None:
            self.pad_family = "steam"             # Steam turns its controller into keys outside games
            self.command(steam)
            return
        if name is not None and k not in (Qt.Key_Escape, Qt.Key_Backspace, Qt.Key_Return, Qt.Key_Enter) and \
                self.pad_family and not self.pads.steam_as_keys():
            self.pad_family = ""                  # typing on the keyboard: show keyboard keys
        elif name is not None and self.pads.steam_as_keys() and self.pad_family != "steam" and not self.pads.devices:
            self.pad_family = "steam"             # Steam turns its controller into keys outside games
        if name is None:
            page = self.current_page()
            text = e.text()
            if page is not None and self.overlay is None and text and page.type_text(text):
                self.update()
                return
            if k == Qt.Key_I:
                self.command("x")
                return
            super().keyPressEvent(e)
            return
        self.command(name)

    def command(self, name: str) -> None:
        """One input, whatever it came from: up/down/left/right, a (confirm), b (back), x (details), lb/rb (tabs),
        start (go to ✕), select."""
        gcguard.defer()                        # no slow garbage collection in the middle of moving around
        if self._skip_intro():
            return
        before = self._focus_key()
        try:
            self._command(name)
        except Exception:
            log.exception("couch mode: handling %s failed", name)
        self._sound(name, before)
        self.update()
    MOVES = ("up", "down", "left", "right", "lb", "rb", "lt", "rt", "start", "home")
    _FOCUS_ATTRS = ("focus", "row", "col", "chip", "gi", "shelf", "filter", "cols", "side", "topic")

    def _focus_key(self) -> tuple:
        """Where the selector is (to hear it move only when it really moved)."""
        key = [self.tab, self.zone, self.top_index, self.button_index, tuple(self.index.values()), len(self.stack)]
        for obj in (self.current_page(), self.keyboard, self.overlay):
            if obj is None:
                key.append(None)
                continue
            d = vars(obj)
            # (a dict too: Discover keeps the focused tile of each shelf in one — left / right made no sound)
            key.append((id(obj),) + tuple(tuple(sorted(v.items())) if isinstance(v, dict) else v
                                          for a in self._FOCUS_ATTRS for v in [d.get(a)]
                                          if isinstance(v, (int, str, dict))))
        return tuple(key)

    def _sound(self, name: str, before: tuple) -> None:
        """A blip when pressing into something, a tick when the selector moved."""
        if name == "a":
            self.sounds.play("select")
        elif name in self.MOVES and self._focus_key() != before:
            self.sounds.play("move")

    def current_page(self) -> Page | None:
        """The page that has the screen: an opened game page, or the Store / Wishlist / Settings tab."""
        if self.stack:
            return self.stack[-1]
        return self.pages.get(self.tab)

    def _command(self, name: str) -> None:
        if self.keyboard is not None:
            self.keyboard.command(name)
            return
        if self.overlay is not None:
            self.menus.command(name)
            return
        if name == "home":                          # the PS / Xbox / Steam button: back to Home
            self._switch_tab(T_HOME, force=True)
            return
        if name == "select":                        # View / Create: search the Store from anywhere
            self._switch_tab(T_STORE)
            self.pages[T_STORE].open_keyboard()
            return
        if name in ("lb", "rb"):
            self._switch_tab((self.tab + (1 if name == "rb" else -1)) % len(TABS))
            return
        if name == "start":
            self.zone, self.top_index = "top", X_INDEX
            return
        if self.zone == "top":
            if name == "left":
                self.top_index = max(0, self.top_index - 1)
            elif name == "right":
                self.top_index = min(X_INDEX, self.top_index + 1)
            elif name == "down":
                self.zone = "main"
            elif name == "b":
                self.zone = "main"
            elif name == "a":
                if self.top_index == X_INDEX:
                    self.playing.request_exit()
                else:
                    self._switch_tab(self.top_index, force=True)
                    self.zone = "main"
            return
        page = self.current_page()
        if page is not None:
            self.zone = "main"
            r = page.command(name)
            if r == "top":
                self.zone, self.top_index = "top", self.tab
            elif r == "back":
                if self.stack:
                    self.pop_page()
                else:
                    self.zone, self.top_index = "top", X_INDEX
            return
        if self.zone == "buttons":
            n = len(self.playing.buttons())
            if name == "left":
                self.button_index = max(0, self.button_index - 1)
            elif name == "right":
                self.button_index = min(n - 1, self.button_index + 1)
            elif name in ("down", "b"):
                self.zone = "main"
            elif name == "up":
                self.zone, self.top_index = "top", self.tab
            elif name == "a":
                btns = self.playing.buttons()
                if 0 <= self.button_index < len(btns):
                    btns[self.button_index][1]()
            elif name == "x":
                self.game_menu.open_focused()
            return
        # main zone
        if self.tab == T_DOWNLOADS:
            rows = self.downloads_tab.rows()
            n = len(rows)
            i = self.index[T_DOWNLOADS]
            if name in ("lt", "rt") and n:
                self.index[T_DOWNLOADS] = max(0, min(n - 1, i + (5 if name == "rt" else -5)))
            elif name == "up":
                if i == 0 or not n:
                    self.zone, self.top_index = "top", self.tab
                else:
                    self.index[T_DOWNLOADS] -= 1
            elif name == "down" and n:
                self.index[T_DOWNLOADS] = min(n - 1, i + 1)
            elif name == "a" and n:
                self.downloads_tab.row_menu(*rows[min(i, n - 1)])
            elif name == "x":
                self.downloads_tab.pause_or_resume_all()
            elif name == "b":
                self.zone, self.top_index = "top", X_INDEX
            return
        items = self._items()
        n = len(items)
        i = self.index[self.tab]
        cols = self.library_tab.grid_cols() if self.tab == T_LIBRARY else n or 1
        if name in ("lt", "rt") and n:              # triggers: jump (two rows in the grid, five games on the shelf)
            step = cols * 2 if self.tab == T_LIBRARY else 5
            self._move(max(0, min(n - 1, i + (step if name == "rt" else -step))))
        elif name == "left" and n:
            self._move(max(0, i - 1))
        elif name == "right" and n:
            self._move(min(n - 1, i + 1))
        elif name == "up":
            if self.tab == T_LIBRARY and i >= cols:
                self._move(i - cols)
            elif self.tab == T_HOME and n:
                self.zone, self.button_index = "buttons", 0
            else:
                self.zone, self.top_index = "top", self.tab
        elif name == "down" and self.tab == T_LIBRARY and n:
            if i + cols < n:
                self._move(i + cols)
            elif i // cols < (n - 1) // cols:
                self._move(n - 1)
        elif name == "a" and n:
            self.playing.primary(items[i])
        elif name == "a" and not n:
            self._switch_tab(T_STORE)
        elif name == "x" and n:
            self.game_menu.open_focused()
        elif name == "b":
            self.zone, self.top_index = "top", X_INDEX

    def _switch_tab(self, tab: int, force: bool = False) -> None:
        if tab == self.tab and not self.stack and not force:
            return
        self.pads.cancel_repeat()
        self.stack.clear()
        self.tab = tab
        self.top_index = tab
        self.zone = "main"
        if tab == T_DOWNLOADS:
            self.downloads_tab.opened_at = {"at": time.perf_counter(), "data": None}  # logged once drawn with its list
            self.bridge.call(self.bridge.core.downloads_snapshot(), self.downloads_tab.listed, owner=self)
        page = self.pages.get(tab)
        if page is not None:
            try:
                page.activate()
            except Exception:
                log.exception("couch mode: opening %s failed", TABS[tab])
        self.backdrop.refresh()
        self.frames.kick_focus()

    def focus_entry(self, entry_id: int | None) -> None:
        """Put the selection on this game (Home's shelf and the Library grid) — e.g. the one chosen on the desktop."""
        if entry_id is None:
            return
        for tab in (T_HOME, T_LIBRARY):
            pos = next((k for k, x in enumerate(self._items(tab)) if x.id == entry_id), None)
            if pos is not None:
                self.index[tab] = pos
        self.backdrop.refresh()
        self.update()

    def selected_entry_id(self) -> int | None:
        """The game couch mode was on (for the desktop's Library when it closes)."""
        e = self._focused_entry()
        if e is None and self.stack:
            e = getattr(self.stack[-1], "e", None)
        return getattr(e, "id", None) or self.in_front.last_game

    def settings_changed(self, key: str) -> None:
        """A setting changed (here, or on the desktop while couch mode is open): what couch mode keeps of it follows."""
        st = self.actions.settings
        if key == "reduce_motion":
            self.reduce_motion = bool(st.get("reduce_motion"))
            self.toasts.reduce_motion = self.reduce_motion
        elif key in ("couch_ui_scale", "theme_accent", "theme_contrast"):
            self._drop_caches()
        elif key == "couch_steady_frames":
            self.frames.set_pace(self.screen())
        elif key in ("sources_enabled", "hide_withdrawn_games", "hide_adult_games"):
            store = self.pages[T_STORE]
            store.loaded = False                       # Discover is built again: now, or when the Store opens next
            if self.tab == T_STORE and not self.stack:
                store.activate()
        elif key in ("couch_screen", "couch_window", "couch_resolution") and self.isVisible() and \
                not self.isActiveWindow():
            self.placing.apply(None)                  # (changed on the desktop; couch mode's own change asks)
        elif key == "own_overlay":
            from ezgd.ui import steam_bpm             # the Steam button over a game: the quick menu's, or Steam's
            if self.in_front.own_overlay() and [i for i in self.running if i not in self.suspended] and \
                    steam_bpm.steam_running():
                self.in_front.bpm_timer.start()
            elif not self.in_front.own_overlay():
                self.in_front.bpm_timer.stop()
        page = self.pages.get(T_SETTINGS)
        if page is not None and self.tab == T_SETTINGS and not self.stack:
            page._build()
        self.frames.dirty = True
        self.update()

    def _move(self, i: int) -> None:
        if i == self.index[self.tab]:
            return
        self.index[self.tab] = i
        self.backdrop.refresh()
        self.frames.kick_focus()

    def open_game(self, games: list, update: dict | None = None) -> None:
        """A game's page (from the Store, the Wishlist, or the Library's Update)."""
        if not games:
            return
        page = GamePage(self, games, update)
        self.stack.append(page)
        self.zone = "main"
        page.activate()
        self.backdrop.refresh()
        self.update()

    def open_setup(self, e) -> None:
        """A game that is not ready yet: "Finish setup" — every step to Play, ticked off as it happens."""
        if self.stack and isinstance(self.stack[-1], GameSetupPage) and self.stack[-1].id == e.id:
            return
        page = GameSetupPage(self, e)
        self.stack.append(page)
        self.zone = "main"
        page.activate()
        self.backdrop.refresh()
        self.update()

    def open_game_settings(self, e, back_to_game: bool = False) -> None:
        """A game's start settings (Manage → Game settings, or the quick menu while it runs — then B goes back
        into the game)."""
        page = GameSettingsPage(self, e, back_to_game)
        self.stack.append(page)
        self.zone = "main"
        page.activate()
        self.backdrop.refresh()
        self.update()

    def pop_page(self) -> None:
        if self.stack:
            self.stack.pop()
            self.frames.drop_layers("gameinfo")                # a game page's text column is big (12 MB at 4K)
        if self.in_front.visiting and not self.stack:          # the visit is over (going back to the game ends it too)
            QTimer.singleShot(0, self, lambda: self.in_front.back_to_desktop() if self.in_front.visiting
                              and not self.stack else None)
        self.zone = "main"
        self.backdrop.refresh()
        self.update()

    def _hit_at(self, pos) -> tuple[str, int] | None:
        for rect, kind, idx in reversed(self._hit):
            if rect.contains(QPointF(pos)):
                return kind, idx
        return None

    def mouseMoveEvent(self, e) -> None:                      # noqa: N802
        if self.cursor().shape() == Qt.BlankCursor:
            self.setCursor(Qt.ArrowCursor)
        before = self._focus_key()
        try:
            self._hover(e)
        finally:
            if self._focus_key() != before:
                self.sounds.play("move")               # the mouse moved the selector too

    def _hover(self, e) -> None:
        h = self._hit_at(e.position())
        if self.keyboard is not None:
            if h and h[0] == "key":
                self.keyboard.hit(h[1], False)
            if h != getattr(self, "_hovered", None):
                self._hovered = h
                self.update()
            elif h and h[0] == "key":
                self.update()
            return
        if self.overlay is not None:
            if h and h[0] == "overlay" and h[1] != self.overlay.focus:
                self.overlay.focus = h[1]
                self.update()
            return
        if not h:
            return
        kind, idx = h
        if kind == "tab" or kind == "x":
            self.zone, self.top_index = "top", idx
        elif kind == "button":
            self.zone, self.button_index = "buttons", idx
        elif kind == "row":
            self.zone = "main"
            self.index[T_DOWNLOADS] = idx
        self.update()

    def mousePressEvent(self, e) -> None:                     # noqa: N802
        if self._skip_intro():
            return
        if e.button() in (Qt.BackButton, Qt.RightButton):     # (a Steam controller's left trigger is a right click)
            if self.keyboard is not None and not self.pads.steam_as_keys():
                self.keyboard.cancel()
                self.update()
                return
            self.command("b")
            return
        if e.button() != Qt.LeftButton:
            return
        h = self._hit_at(e.position())
        if h and h[0] != "kb_panel":
            self.sounds.play("select")                 # a click into something
        if h and h[0] == "x":
            self.keyboard = None
            self.playing.request_exit()
            self.update()
            return
        if h and h[0] == "toast":
            t = self.toasts.items[h[1]] if 0 <= h[1] < len(self.toasts.items) else None
            self.toasts.dismiss(h[1])
            if t and t.get("action"):
                try:
                    t["action"][1]()
                except Exception:
                    log.exception("couch mode: message action failed")
            return
        if self.keyboard is not None:
            kb_hit = next(((k, i) for r, k, i in reversed(self._hit)
                           if k in ("key", "kb_close", "kb_panel") and r.contains(e.position())), None)
            if kb_hit and kb_hit[0] == "key":
                self.keyboard.typed = not self.pads.steam_as_keys()
                self.keyboard.hit(kb_hit[1], True)
            elif kb_hit is None or kb_hit[0] == "kb_close":
                self.keyboard.cancel()
            self.update()
            return
        if self.overlay is not None:
            if h and h[0] == "overlay":
                self.overlay.focus = h[1]
                self.menus.command("a")
            self.update()
            return
        if not h:
            return
        kind, idx = h
        try:
            if kind == "tab":
                self._switch_tab(idx, force=True)
            elif kind == "button":
                btns = self.playing.buttons()
                if 0 <= idx < len(btns):
                    btns[idx][1]()
            elif kind == "page":
                page = self.current_page()
                if page is not None:
                    self.zone = "main"
                    page.hit(idx, True)
            elif kind == "row":
                rows = self.downloads_tab.rows()
                if self.index[T_DOWNLOADS] == idx and 0 <= idx < len(rows):
                    self.downloads_tab.row_menu(*rows[idx])
                self.index[T_DOWNLOADS] = idx
                self.zone = "main"
            elif kind == "tile":
                # the first click selects (the shelf moves), a click on the selected game plays it
                items = self._items()
                if self.zone == "main" and self.index[self.tab] == idx and 0 <= idx < len(items):
                    self.playing.primary(items[idx])
                else:
                    self.zone = "main"
                    self._move(idx)
        except Exception:
            log.exception("couch mode: click failed")
        self.update()

    def wheelEvent(self, e) -> None:                          # noqa: N802
        """One notch of the wheel moves once, however many parts the mouse sends it in (see wheel_steps)."""
        if self._wheel is None:
            from ezgd.ui.wheel_steps import WheelSteps
            self._wheel = WheelSteps()
        if self.overlay is not None:
            if self.overlay.menu and e.angleDelta().y():
                step = self._wheel.steps(e)
                if step:
                    self.menus.command("up" if step > 0 else "down")
                    self.update()
            return
        if self.keyboard is not None:
            return
        step = self._wheel.steps(e)
        if not step:
            return
        if self.current_page() is None and self.tab == T_HOME:
            self.command("left" if step > 0 else "right")
        else:
            self.command("up" if step > 0 else "down")

    def _ratings_changed(self) -> None:
        if not self._exiting:
            self.update()

    def closeEvent(self, e) -> None:                          # noqa: N802
        if not self._exiting:
            e.ignore()                     # Alt+F4 / the window manager: the same as the ✕ (asks if a game runs)
            self.playing.request_exit()
            return
        if self.isMinimized():
            self.wc.unminimize_unseen()    # (not remembered minimized by a window-memory tool: see OwnAppId)
        self._shutdown()
        e.accept()
        self.closed.emit()

    def force_close(self) -> None:
        """The app is quitting: close without asking (games keep running, as when the app quits normally)."""
        self._exiting = True
        self.close()

    def _shutdown(self) -> None:
        self.sounds.stop()
        from ezgd.platform import awake
        awake.shared().release("couch")
        if self.quick is not None:
            self.quick.hide()
            self.quick.deleteLater()
            self.quick = None
        if self.suspended:                               # leaving couch mode: nothing may stay frozen unseen
            self.bridge.call(self.bridge.core.library_call("resume_all"), lambda _r: None, lambda _e: None)
        if self.browser is not None and self.browser.active:
            browser, self.browser = self.browser, None
            browser.active = False                       # leaving couch mode closes its browser too
            browser._tick.stop()                         # (the window outlives couch mode: no more stick steps)
            browser.overlay.hide()
            browser.dlg.close()                          # (a download keeps going: the window only hides)
        self._clock.stop()
        for part in self.parts:
            part.shut()
        self.wc.forget()
        self.toasts.stop()
        try:
            self._ratings.changed.disconnect(self._ratings_changed)   # the store outlives this window
        except (RuntimeError, TypeError, AttributeError):
            pass
        intro, self.intro = self.intro, None
        if intro is not None:
            try:
                intro.finished.disconnect(self._intro_over)
            except (RuntimeError, TypeError):
                pass
            intro.stop()                                 # no sound after couch mode is gone
        self.images.shutdown()
        try:
            self.pads.stop()
        except Exception:
            log.exception("couch mode: closing the controllers failed")
    MIN_DESIGN_H = 600                    # the layouts need at least this many design units of height (1080 = 100 %)
    _s_memo: tuple = (None, 1.0)

    def _s(self) -> float:
        """Couch mode's scale: 1.0 draws the 1080-unit design on a 1080-pixel-high window. The interface size
        setting multiplies it — up to what still fits the screen (200 % on a 1440-high window: about 180 %).
        (Asked for a few dozen times per frame: worked out again only when the height or the setting changed.)"""
        h, setting = self.height(), self.actions.settings.get("couch_ui_scale")
        memo = self._s_memo
        if memo[0] == (h, setting):
            return memo[1]
        scale = int(setting or 100) / 100
        s = max(0.55, min(2.2, h / 1080)) * scale
        s = max(0.4, min(3.0, s, max(1.0, h / self.MIN_DESIGN_H)))
        self._s_memo = ((h, setting), s)
        return s

    def _font(self, px: float, weight: int = 400) -> QFont:
        key = (max(9, int(px)), weight)
        f = self._fonts.get(key)
        if f is None:
            f = QFont(self.font())
            f.setPixelSize(key[0])
            f.setWeight(QFont.Weight(weight))
            self._fonts[key] = f
        return f

    def _request(self, area=None) -> None:
        """Ask for a frame of ``area`` (a QRect / QRegion; the whole window when None)."""
        if area is None:
            QWidget.update(self)
        else:
            QWidget.update(self, area)

    def _render(self, rect: QRect, device=None) -> None:
        """One frame (``rect``: the part that changed; everything else on screen stays as it is). ``device``: where
        to draw (this window when None)."""
        if rect.width() <= 1 and rect.height() <= 1 and not self.frames.dirty:
            return                                      # the frame pump's keep-alive: the picture stays as it is
        t0 = self.frames.frame_now = time.perf_counter()
        self.frames.focus_step()
        p = QPainter(device if device is not None else self)
        self.images.frame_dpr = max(1.0, float(self.devicePixelRatioF()))   # (one answer for every tile)
        try:
            if self.gpu_paint and rect != self.rect():
                p.setClipRect(rect)                     # (Qt clips a widget's paint event itself; OpenGL does not)
            p.setRenderHint(QPainter.Antialiasing)
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            p.setRenderHint(QPainter.TextAntialiasing)
            self._hit = []
            self.tiles.clip = QRectF(rect)
            self.tiles.focus_rect = None
            p.setBrush(Qt.NoBrush)
            if self.intro is not None and self.intro.active and self.intro.paint(p, self.width(), self.height()):
                return                                  # the intro covers everything
            self.backdrop.paint(p)
            page = self.current_page()
            if page is not None:
                page.paint(p)
                p.setBrush(Qt.NoBrush)
            elif self.tab == T_HOME:
                self.home_tab.paint(p)
            elif self.tab == T_LIBRARY:
                self.library_tab.paint(p)
            else:
                self.downloads_tab.paint(p)
            splash = self.overlay is not None and self.overlay.tag == "starting"
            if not splash:
                self.top_bar.paint(p)
                self.prompts.paint(p)
                self.toast_view.paint(p)
            if self.overlay is not None:
                p.setBrush(Qt.NoBrush)
                self.menus.paint(p)
            if self.keyboard is not None:
                p.setBrush(Qt.NoBrush)
                self.keyboard.paint(p)
                self._hit.append((self.top_bar.x_rect(), "x", X_INDEX))
            if self.intro is not None and self.intro.showing:
                self.intro.paint(p, self.width(), self.height())    # fading out over couch mode
            self._paint_failed = False
        except Exception:
            if not self._paint_failed:
                log.exception("couch mode: drawing failed")
            self._paint_failed = True
            # never a blank screen without a way out: a plain page with the ✕
            p.fillRect(self.rect(), QColor(theme.CURRENT.bg0))
            self._hit = []
            try:
                self.top_bar.paint_x(p)
                p.setPen(QColor("white"))
                p.setFont(self._font(22))
                p.drawText(self.rect(), Qt.AlignCenter, "Something went wrong drawing couch mode.\nPress ✕ (top right) "
                           "or Esc to leave.")
            except Exception:
                pass
        finally:
            p.end()
            self.images.frame_dpr = 0.0
            if self.frames.focus_t0 is not None:              # still growing: that tile again on the next frame
                if self.tiles.focus_rect is not None:
                    self.frames.update_area(self.tiles.focus_rect)
                else:
                    self.frames.schedule()
            opening = self.downloads_tab.opened_at
            if opening is not None and opening["data"] is not None and self.tab == T_DOWNLOADS:
                self.downloads_tab.opened_at = None
                now = time.perf_counter()
                log.info("couch Downloads tab opened: %d download(s) (%d listed, %d in-app browser, %d installing) — "
                         "list in %d ms, drawn in %d ms (this frame %.1f ms)", opening["all"],
                         len(self.downloads_tab.downloads),
                         len(self.downloads_tab.browser_downloads), len(self.installing.extraction),
                         opening["data"] * 1000,
                         (now - opening["at"]) * 1000, (now - t0) * 1000)
            self.frames.meter_frame((time.perf_counter() - t0) * 1000, rect.width() * rect.height() < self.width() *
                                    self.height() * 0.9)


class CouchWindow(_Couch, QWidget):
    """Couch mode (drawn with QPainter; see make_couch for how its frames reach the screen)."""
    closed = Signal()
    gpu = False
    gpu_paint = False

    def paintEvent(self, e) -> None:                          # noqa: N802
        self._render(e.rect())


class CouchGLWindow(_Couch, QOpenGLWidget):
    """Couch mode drawn by the graphics card (Settings → GPU acceleration): the same QPainter code, but on Qt's
    OpenGL paint engine — pictures become textures that stay on the GPU (tiles, backgrounds, cached layers are
    uploaded once), shapes and text are drawn by OpenGL with 4× multisampling. The CPU only describes the frame.

    Frames keep their contents (PartialUpdate): the pump's keep-alive frames draw nothing, and a moving focus redraws
    only its tile, as on the CPU.

    ``gpu_failed`` is sent when OpenGL does not start (no context, nothing drawn after GL_CHECK_MS): the main
    window then opens couch mode drawn by the CPU instead."""
    closed = Signal()
    gpu_failed = Signal(str)
    gpu = True
    gpu_paint = True
    GL_CHECK_MS = 4000

    def __init__(self, actions, entries: list, running: set[int]):
        from PySide6.QtGui import QSurfaceFormat
        self._gl_full = True                      # the next frame redraws everything
        self._gl_region = QRegion()               # … else what changed since the last frame
        super().__init__(actions, entries, running)
        fmt = QSurfaceFormat.defaultFormat()
        fmt.setSamples(4)                         # smooth edges for rounded tiles, pills and text
        fmt.setDepthBufferSize(24)
        fmt.setStencilBufferSize(8)               # clip paths
        self.setFormat(fmt)
        self.setUpdateBehavior(QOpenGLWidget.PartialUpdate)
        self.setTextureFormat(0x8058)             # GL_RGBA8
        self._gl_started = False
        self._gl_frames = 0
        self._gl_checks = 0

    def open(self, screen=None) -> None:
        super().open(screen)
        QTimer.singleShot(self.GL_CHECK_MS, self, self._gl_check)

    def _gl_check(self) -> None:
        """Has OpenGL drawn a frame since couch mode opened? (Checked while it is on screen.)"""
        if self._exiting or (self._gl_started and self._gl_frames and self.isValid()):
            return
        if not self.isVisible() or self.isMinimized():
            self._gl_checks += 1
            if self._gl_checks < 30:                          # not on screen yet: look again later
                QTimer.singleShot(self.GL_CHECK_MS, self, self._gl_check)
            return
        why = ("no OpenGL context" if not self._gl_started or not self.isValid() else "no frame drawn")
        log.warning("couch mode: GPU drawing failed (%s)", why)
        self.gpu_failed.emit(why)

    def _request(self, area=None) -> None:
        if area is None:
            self._gl_full = True
        else:
            self._gl_region = self._gl_region | QRegion(area)
        QOpenGLWidget.update(self)

    def grab(self, rect=None):
        """A picture of the window (smoke tests, --screenshot): a whole new frame, read back from the graphics card
        (QWidget.grab does not read an OpenGL window's frames everywhere)."""
        self._gl_full = True
        img = self.grabFramebuffer()
        if img.isNull():
            return QOpenGLWidget.grab(self) if rect is None else QOpenGLWidget.grab(self, rect)
        pm = QPixmap.fromImage(img)
        pm.setDevicePixelRatio(self.devicePixelRatioF())
        if rect is not None and rect.isValid():
            r = self.devicePixelRatioF()
            pm = pm.copy(QRect(round(rect.x() * r), round(rect.y() * r), round(rect.width() * r),
                               round(rect.height() * r)))
        return pm

    def initializeGL(self) -> None:                           # noqa: N802
        self._gl_started = True
        try:
            from PySide6.QtGui import QOpenGLContext
            f = QOpenGLContext.currentContext().functions()
            log.info("couch mode: drawn by the GPU (%s, OpenGL %s)", f.glGetString(0x1F01), f.glGetString(0x1F02))
        except Exception:
            log.info("couch mode: drawn by the GPU (OpenGL)")

    def resizeGL(self, w: int, h: int) -> None:               # noqa: N802
        self._gl_full = True                                  # a new framebuffer: draw all of it

    def paintGL(self) -> None:                                # noqa: N802
        if self._gl_full:
            rect = self.rect()
        elif self._gl_region.isEmpty():
            rect = QRect(0, 0, 1, 1)                          # nothing changed: the frame stays as it is
        else:
            rect = self._gl_region.boundingRect().intersected(self.rect())
        self._gl_full, self._gl_region = False, QRegion()
        self._render(rect)
        self._gl_frames += 1


def gpu_available() -> bool:
    """Can couch mode draw with OpenGL here? (Not on Qt's test platforms, or when no OpenGL context can be made.)"""
    import os
    if os.environ.get("EZGD_COUCH_GPU") == "0":
        return False
    if QApplication.platformName() in ("offscreen", "minimal") and os.environ.get("EZGD_COUCH_GPU") != "1":
        return False
    try:
        from PySide6.QtGui import QOpenGLContext
        ctx = QOpenGLContext()
        return bool(ctx.create())
    except Exception:
        return False


class _Presenter(QOpenGLWidget):
    """A 1-pixel OpenGL child: with it, Qt hands the whole window's frames to the screen through the graphics card
    (only the changed parts are uploaded as a texture) instead of passing a 33 MB picture per 4K frame to the
    desktop. Couch mode is drawn exactly as before."""

    def paintGL(self) -> None:                                # noqa: N802
        from PySide6.QtGui import QOpenGLContext
        ctx = QOpenGLContext.currentContext()
        if ctx is not None:
            f = ctx.functions()
            f.glClearColor(0.0, 0.0, 0.0, 1.0)
            f.glClear(0x00004000)                             # GL_COLOR_BUFFER_BIT


def make_couch(actions, entries: list, running: set[int], gpu_drawing: bool = True):
    """Couch mode's window. One switch (Settings → GPU acceleration): on, it is drawn by the GPU — and if that
    window cannot be made, drawn by the CPU with its frames still shown through the GPU; off (or ``gpu_drawing``
    False after OpenGL failed this run), the CPU does everything. (A second switch for "frames through the GPU"
    only mattered with GPU acceleration off, where it went against that choice — merged into this one.)"""
    gpu = gpu_drawing and actions.settings.get("gpu_acceleration", False) and gpu_available()
    if gpu:
        try:
            w = CouchGLWindow(actions, entries, running)
            log.info("couch mode: GPU acceleration on")
            return w
        except Exception:
            log.exception("couch mode: GPU drawing unavailable; drawing with the CPU")
    w = CouchWindow(actions, entries, running)
    if gpu:
        try:
            w._presenter = _Presenter(w)
            w._presenter.setGeometry(0, 0, 1, 1)
            w._presenter.setAttribute(Qt.WA_TransparentForMouseEvents)
            w.gpu = True
            log.info("couch mode: frames shown through the GPU (OpenGL)")
        except Exception:
            log.exception("couch mode: GPU presentation unavailable; frames go through the CPU")
    return w
