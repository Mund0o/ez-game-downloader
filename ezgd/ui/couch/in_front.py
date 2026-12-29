"""Who has the screen: couch mode, a game, Steam or the desktop, and handing it over."""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from ezgd.ui.couch.part import CouchPart
from ezgd.ui.couch.words import T_HOME
from ezgd.ui.window_control import bring_game_forward

if TYPE_CHECKING:
    from ezgd.ui.couch.window import CouchWindow

log = logging.getLogger(__name__)


def _log_x_focus(why: str) -> None:
    """Which X11 window has the focus a moment after a game was given the screen — what Steam picks a Steam
    controller's layout by (a game it knows: its layout; a Wayland window or nothing: the desktop layout)."""
    import shutil
    from ezgd.ui import steam_bpm
    if not shutil.which("xprop") or not os.environ.get("DISPLAY"):
        return                                          # (nothing to read it with)
    time.sleep(0.7)
    title = steam_bpm.active_x_title()
    log.info("%s: the active X11 window is now %s", why, f"“{title}”" if title else
             "none (a Wayland window has the focus, or nothing)")


class InFront(CouchPart):
    def __init__(self, w: CouchWindow):
        super().__init__(w)
        self.idle_away = QTimer(self.w)                      # tabbed out by the user: stop forcing ourselves on top
        self.idle_away.setSingleShot(True)
        self.idle_away.setInterval(1200)
        self.idle_away.timeout.connect(self._user_left)
        self.refocus = QTimer(self.w)                        # a pop-up took the focus while a game starts
        self.refocus.setSingleShot(True)
        self.refocus.setInterval(120)
        self.refocus.timeout.connect(self._take_focus_back)
        self.on_promote = None                   #   shown unless asked (then on_promote, and it opens for real)
        self.on_desktop = None                   # … and back to the desktop app when its game ends or is quit there
        self.visiting = False                   # shown for a moment from the quick menu (game settings): put away
        #                                          again when the player goes back to the game
        self.bpm_timer = QTimer(self.w)           # Steam controller + a game: its Steam button opens the quick menu
        self.bpm_timer.setInterval(1500)
        self.bpm_timer.timeout.connect(self.steam_tick)
        self.last_game: int | None = None       # the game played most recently (what the quick menu is for)
        self.away: str | None = None             # stepped aside for: "browser" | "installer" | "steam"
        self.minimize_timer = QTimer(self.w)
        self.minimize_timer.setSingleShot(True)
        self.minimize_timer.timeout.connect(self.step_aside)

    def shut(self) -> None:
        for t in (self.minimize_timer, self.idle_away, self.bpm_timer, self.refocus):
            t.stop()

    def step_aside(self) -> None:
        """A game started from couch mode is running: get out of its way (couch mode comes back when it ends)."""
        if self.playing_here() and not self.w._exiting and not self.w.isMinimized():
            self.minimize_timer.stop()
            if self.w.overlay is not None and self.w.overlay.tag == "starting":
                self.w.overlay = None
            self.w.wc.keep_above(False)
            self.w.showMinimized()

    def step_away(self, reason: str) -> None:
        """Make room for a window that needs the mouse (in-app browser, installer, Steam)."""
        if self.w._exiting:
            return
        self.away = reason
        self.w.wc.keep_above(False)
        self.w.showMinimized()

    def come_back_from(self, reason: str) -> None:
        if self.away == reason:
            self.away = None
            self.come_back()

    def come_back(self) -> None:
        if self.w._exiting:
            return
        if self.w.background:                             # the quick menu over a desktop-started game: the game ended
            self.back_to_desktop()                     # or was quit — back to the desktop app, never couch mode
            return
        _screen, _geo, mode = self.w.placing.display_target()
        if mode == "fullscreen":
            if self.w.isMinimized() or not self.w.isFullScreen():
                self.w.showFullScreen()
        elif self.w.isMinimized() or self.w.isFullScreen():
            self.w.placing.place(self.w, self.w.wc)            # the borderless / custom window chosen in Settings
        self.w.raise_()
        self.w.activateWindow()
        handle = self.w.windowHandle()
        if handle is not None:
            handle.requestActivate()
        self.w.wc.keep_above(True)
        self.w.wc.activate()                              # Wayland would not give the focus back by itself
        QTimer.singleShot(250, self.w, self.w.placing.fit)

    def put_steam_away(self) -> None:
        from ezgd.ui import steam_bpm
        from ezgd.ui.window_control import hide_steam_windows
        if self.w._exiting:
            return
        if steam_bpm.big_picture_in_front():
            self._close_big_picture()                   # closed, Steam stays in the back
        elif hide_steam_windows(only_active=True):
            self.regain_screen()

    def _close_big_picture(self) -> bool:
        from ezgd.ui import steam_bpm
        if not steam_bpm.close_big_picture():
            return False
        for ms in (1800, 3300):                         # after Steam has put its desktop window up (and it went)
            QTimer.singleShot(ms, self.w, self.regain_screen)
        return True

    def regain_screen(self) -> None:
        """The screen goes back to what should have it: the quick menu (when open), else what had it when the guide
        button was pressed — the game being played, or couch mode."""
        if self.w._exiting:
            return
        playing = [i for i in self.w.running if i not in self.w.suspended]
        front = self.w.pad_input._front or ("game" if playing else "couch")
        if self.w.quick is not None and self.w.quick.isVisible():
            self.w.quick.wc.activate()                    # the quick menu keeps the screen
        elif front == "couch" or not playing:
            if self.w.isVisible() and not self.w.isMinimized() and not self.w.background:
                self.w.wc.activate()
        elif self.last_game in self.w.running:
            game = next((x for x in self.w.entries if x.id == self.last_game), None)
            if game is not None and self.last_game not in self.w.suspended:
                self.give_game_screen(game.id, f"Steam's window put away: back to {game.title}")

    def own_overlay(self) -> bool:
        """"Our overlay instead of Steam's" (Settings): the quick menu is ours over the game (Steam's overlay stays in
        it, for its FPS counter, but never opens on the guide button or Shift+Tab). Off, Steam's overlay is the one
        there, and the quick menu does not show at all (the user's rule, 2026-10-28)."""
        return bool(self.actions.settings.get("own_overlay", False))

    def promote(self) -> None:
        """Couch mode made in the background for the quick menu becomes the real, full-screen couch mode."""
        self.w.background = False
        self.w._opened = True                            # (no intro: it is a step in the middle of playing)
        if self.on_promote is not None:
            self.on_promote()
        self.w.open(self.w.placing.live_target() or QApplication.primaryScreen())

    def visit_from_desktop(self) -> None:
        """Couch mode's screens for a moment (game settings from the quick menu of a desktop-started game): shown
        now, put away again when the player goes back to the game."""
        self.visiting = True
        self.promote()

    def end_visit(self, game_gone: bool = False) -> None:
        self.visiting = False
        self.w.background = True
        self.w.wc.keep_above(False)
        self.w.hide()
        if self.on_desktop is not None:
            self.on_desktop(game_gone)                  # (back to the game: the desktop app stays behind it)

    def back_to_desktop(self) -> None:
        """The game of a desktop start ended (or was quit from the quick menu): the desktop app is where the player
        came from. The hidden couch mode stays only while it holds a suspended game (closing it continues those)."""
        if self.visiting:
            self.end_visit(game_gone=True)
        elif self.on_desktop is not None:
            self.on_desktop(True)
        QTimer.singleShot(400, self.w, self.dismiss_background)

    def dismiss_background(self) -> None:
        """Back to the game from the quick menu of a desktop-started game: the hidden couch mode goes again (not
        while it holds a suspended game — closing would let that one run again)."""
        if self.w.background and not self.w._exiting and not self.w.suspended and \
                not (self.w.quick is not None and (self.w.quick.isVisible() or self.w.quick.opening)):
            self.w.force_close()                          # (not while the menu is on its way: pressed again just now)

    def bring_forward_soon(self, e) -> None:
        """A game switched to from the quick menu: the screen is its as soon as its window is there (a big game
        takes a while to show one)."""
        self.last_game = e.id
        import shiboken6

        def once(n: int) -> None:
            quick = self.w.quick                          # (a Python attribute: readable after the window is gone)
            if quick is not None and shiboken6.isValid(quick) and quick.isVisible():
                return
            self.give_game_screen(e.id, f"switched to {e.title} ({n}/3)")
        for n, ms in enumerate((0, 3000, 10_000), 1):
            # not owned by this window: the hidden couch mode of a desktop start may be gone before the last try
            QTimer.singleShot(ms, lambda n=n: once(n))
        if self.w.background:
            QTimer.singleShot(400, self.w, self.dismiss_background)

    def steam_tick(self) -> None:
        """While a game of ours runs: Steam owns a Steam controller, so its Steam button opens Steam's Big Picture —
        close it and show the quick menu instead (what the guide button does on other controllers). Only with our
        overlay: without it, the Steam button is Steam's over the game."""
        from ezgd.ui import steam_bpm
        playing = [i for i in self.w.running if i not in self.w.suspended]
        if self.w._exiting or not playing or not steam_bpm.steam_running() or not self.own_overlay():
            self.bpm_timer.stop()
            return
        if self.w.quick is not None and self.w.quick.isVisible():
            return
        if steam_bpm.big_picture_in_front() and self._close_big_picture():
            QTimer.singleShot(600, self.w, self.home_held)

    def check_big_picture(self) -> None:
        """The Steam button opened Steam's Big Picture over couch mode: close it and come back (see steam_bpm)."""
        if self.w._exiting or self.w.isActiveWindow() or self.w.playing.launching or self.playing_here() or self.away:
            return
        from ezgd.ui import steam_bpm
        if not steam_bpm.steam_running() or not steam_bpm.big_picture_in_front():
            return
        if self._close_big_picture():
            self.w._switch_tab(T_HOME, force=True)        # the Steam button means "Home" in couch mode
            self.idle_away.stop()
            QTimer.singleShot(700, self.w, self.come_back)

    def playing_here(self) -> bool:
        return any(i in self.w.running and i not in self.w.suspended for i in self.w.playing.launched)

    def _take_focus_back(self) -> None:
        if self.w.playing.launching and not self.w._exiting and not self.w.isActiveWindow() and not self.playing_here():
            self.w.wc.keep_above(True)
            self.w.wc.activate()

    def _user_left(self) -> None:
        """Couch mode stayed in the background: the user chose another window — let it show."""
        if not self.w.isActiveWindow() and not self.w.playing.launching and not self.w._exiting:
            self.w.wc.keep_above(False)

    def game_in_front(self) -> bool:
        """One of our games is being played and has the screen (couch mode is not the active window)."""
        return bool([i for i in self.w.running if i not in self.w.suspended]) and not self.w.isActiveWindow()

    def home_held(self, by_key: bool = False) -> None:
        """The PS / Xbox / Steam button held (or Shift+Tab: ``by_key``): the quick menu over the game (back to it,
        switch games with the current one suspended, couch mode, volume, settings, quit). Only for games this app
        runs — directly or through Steam for its overlay; a game started in Steam itself is not in ``running`` and
        gets nothing. Only with our overlay (Settings): without it Steam's overlay is the one over the game."""
        if self.w._exiting or (self.w.overlay is not None and self.w.overlay.tag in ("closing", "quit-game")):
            return
        if self.w.quick is not None and self.w.quick.isVisible():
            if time.monotonic() - self.w.quick.opened_at > 1.2:   # (not the hold of the tap that just opened it)
                self.w.quick.command("b")               # held again: back to the game
            return
        if not self.own_overlay():
            return
        playing = [i for i in self.w.running if i not in self.w.suspended]
        if not playing and not self.w.suspended:
            return                                    # no game of ours: couch mode is never steered otherwise
        current = self.game_played(playing)
        game = next((e for e in self.w.entries if e.id == current), None)
        self.w.keyboard = None
        if current is not None and game is None:          # started a moment ago: not in couch mode's list yet
            self.bridge.call(self.bridge.core.library_call("get", current),
                             lambda g: self.open_quick(g, by_key=by_key), lambda _err: None, owner=self.w)
            return
        self.open_quick(game, by_key=by_key)

    def game_played(self, playing: list[int]) -> int | None:
        """Of the running (not suspended) games, the one being played: the last started or continued here — else
        (a quick menu made for a desktop start knows none) the one started last. It was the first or last of a set,
        i.e. any of them, with two games running."""
        if self.last_game in playing:
            return self.last_game
        when = {e.id: e.last_played_at or 0 for e in self.w.entries}
        return max(playing, key=lambda i: (when.get(i, float("inf")), i), default=None)   # (not listed yet: newest)

    def open_quick(self, game, checked: bool = False, by_key: bool = False) -> None:
        if self.w._exiting or not self.own_overlay():
            return
        if game is not None and not checked:
            # Steam's overlay open in the game (the quick menu's "Steam overlay"): this press is Steam's — its Steam
            # button closes it — and the quick menu does not open over it
            def answer(busy) -> None:
                if not busy:
                    self.open_quick(game, checked=True, by_key=by_key)
                    return
                log.info("couch mode: Steam's overlay is open in %s — the button is Steam's (it closes it)", game.title)
                if self.w.background:
                    QTimer.singleShot(0, self.w, self.dismiss_background)
            self.bridge.call(self.bridge.core.steam_overlay_busy(game.id), answer, lambda _e: answer(False),
                             owner=self.w)
            return
        log.info("couch mode: %s — quick menu for %s", "Shift+Tab" if by_key else "guide button held",
                 game.title if game else "suspended games")
        from ezgd.ui.couch_quick import QuickMenu
        if self.w.quick is None:
            self.w.quick = QuickMenu(self.w)
        self.w.quick.open_for(game, by_key=by_key)

    def go_to_game(self, e) -> None:
        """Give the screen to a running game (continuing it first when it is suspended): couch mode steps aside and
        the game's window comes to the front."""
        self.last_game = e.id

        def front(_r=None) -> None:
            self.w.suspended.discard(e.id)
            if self.visiting:
                self.end_visit()
            if self.w.background:
                QTimer.singleShot(400, self.w, self.dismiss_background)
            elif not self.w._exiting:
                self.w.overlay = None
                self.minimize_timer.stop()
                self.w.wc.keep_above(False)
                self.w.showMinimized()
            self.give_game_screen(e.id, f"back to {e.title}")
        if e.id in self.w.suspended:
            self.bridge.call(self.bridge.core.library_call("resume", e.id), front,
                             lambda err: self.w.menus.message("Could not continue the game", str(err)), owner=self.w)
        else:
            front()

    def give_game_screen(self, entry_id: int, why: str) -> None:
        """The game's window to the front, with the focus. Not tied to this window: the hidden couch mode of a desktop
        start closes 400 ms after the quick menu, and when the game's processes took longer to list, the answer was
        dropped — the game never got the focus back. (Steam picks a Steam controller's layout by that focus.) Where
        the focus landed is written to the log."""
        def got(pids) -> None:
            if not bring_game_forward(pids):
                log.info("%s: the game's window could not be brought forward (%s)", why,
                         "no processes found" if not pids else "no KWin here")
                return
            log.info("%s: asked KWin to bring the game's window forward (%d processes)", why, len(pids))
            threading.Thread(target=_log_x_focus, args=(why,), name="x-focus", daemon=True).start()
        self.bridge.call(self.bridge.core.library_call("game_processes", entry_id), got,
                         lambda err: log.info("%s: the game's processes could not be listed: %s", why, err))
