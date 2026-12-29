"""What comes from the controllers: which one is in use, its buttons, and who they are for just now."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication

from ezgd.ui.couch.part import CouchPart

if TYPE_CHECKING:
    from ezgd.ui.couch.window import CouchWindow

log = logging.getLogger(__name__)


class PadInput(CouchPart):
    PAD_QUIET_S = 60

    def __init__(self, w: CouchWindow):
        super().__init__(w)
        self._front: str | None = None           # who had the screen at the last press (for the log)
        self._known_pads: set[str] = set()
        self._pad_gone: dict[str, float] = {}    # controller name → when it disconnected (reconnects are quiet)

    def changed(self, names: list) -> None:
        now = time.monotonic()
        for n in self._known_pads - set(names):
            self._pad_gone[n] = now
        new = [n for n in names if n not in self._known_pads and self._announce_pad(n, now)]
        self._known_pads = set(names)
        if new and self.w._opened:
            self.w.toasts.show("Controller connected", ", ".join(new), "success")
        elif self.w.pad_family != self.w.pads.family:
            self.w.pad_family = self.w.pads.family            # (a Steam controller's keys keep its buttons)
            self.w.update()

    def _announce_pad(self, name: str, now: float) -> bool:
        """Whether "Controller connected" is news. Not when the same controller was there a moment ago (Bluetooth,
        or Steam taking its virtual pad away and back), and never for Steam's virtual pad: a friend's Steam
        Controller showed "Controller connected — Microsoft X-Box 360 pad 0" again and again (that is the pad Steam
        makes for it, coming and going)."""
        gone = self._pad_gone.get(name)
        if gone is not None and now - gone < self.PAD_QUIET_S:
            return False
        devs = [d for d in self.w.pads.devices.values() if d.name == name]
        if devs and all(getattr(d, "virtual", False) for d in devs):
            return False
        if self.w.pads.steam_hw and name.lower().startswith("microsoft x-box 360 pad"):
            return False                                  # (Steam's virtual pad, also when it uses Microsoft's ids)
        return True

    def family_changed(self, family: str) -> None:
        self.w.pad_family = family
        self.w.update()

    def accepts(self) -> bool:
        """Never steer couch mode while a game is being played: only when it is the active window, or visible and
        no game is running at all (after a game ends the desktop may not hand focus back right away)."""
        if not self.w.isVisible() or self.w.isMinimized():
            return False
        if self.w.isActiveWindow():
            return True
        return not self.w.running

    def button(self, name: str, pressed: bool) -> None:
        if self.w.browser is not None and self.w.browser.active:
            self.w.browser.button(name, pressed)

    def guide_pressed(self) -> None:
        """The PS / Xbox / Steam button: when Steam handles the controller (Steam Input) it answers the button too
        and brings its own window up over couch mode or the game. Put it away again, right after — and give the
        screen back to what had it when the button was pressed (never couch mode over a game)."""
        from ezgd.ui import steam_bpm
        if not steam_bpm.steam_running():
            return
        if self.w.quick is not None and self.w.quick.isVisible():
            self._front = "quick"
        elif self.w.isActiveWindow():
            self._front = "couch"
        elif [i for i in self.w.running if i not in self.w.suspended]:
            self._front = "game"
        else:
            self._front = "couch"
        from ezgd.ui.window_control import guard_steam
        if guard_steam(3000):                           # instant: KWin puts Steam's window away as it appears
            return
        for ms in (200, 600, 1300):                     # (no KWin: look a few times instead)
            QTimer.singleShot(ms, self.w, self.w.in_front.put_steam_away)

    def pressed(self, name: str) -> None:
        if name == "home" and self.w.in_front.game_in_front() and not self.w.in_front.own_overlay() and \
                not (self.w.quick is not None and self.w.quick.isVisible()):
            return                                        # Steam's overlay is the one over the game: its button
        if name == "home":
            self.guide_pressed()
        if self.w.quick is not None and self.w.quick.isVisible():
            if self.w.pads.family and self.w.pad_family != self.w.pads.family:
                self.w.pad_family = self.w.pads.family        # the controller's prompts again (after keys)
                self.w.quick.update()
            self.w.quick.pointer(False)
            self.w.quick.command(name)                      # the quick menu is over the game
            return
        if name == "home" and self.w.in_front.game_in_front():
            self.w.in_front.home_held()  # a tap of the guide button over a game: the quick menu
            return
        if self.w.browser is not None and self.w.browser.active:
            try:
                self.w.browser.command(name)                # the browser has the screen: the controller drives it
            except Exception:
                log.exception("couch browser: handling %s failed", name)
            return
        if not self.accepts():
            return
        modal = QApplication.activeModalWidget()
        if modal is not None and modal is not self.w:          # a desktop dialog: drive it like a keyboard
            from PySide6.QtGui import QKeyEvent
            key = {"up": Qt.Key_Backtab, "left": Qt.Key_Backtab, "down": Qt.Key_Tab, "right": Qt.Key_Tab,
                   "a": Qt.Key_Space, "b": Qt.Key_Escape}.get(name)
            target = QApplication.focusWidget() or modal
            if key is not None:
                for t in (QKeyEvent.KeyPress, QKeyEvent.KeyRelease):
                    QApplication.sendEvent(target, QKeyEvent(t, key, Qt.NoModifier))
            return
        if self.w.pads.family and self.w.pad_family != self.w.pads.family:
            self.w.pad_family = self.w.pads.family            # back on the controller after using the keyboard
        if self.w.cursor().shape() != Qt.BlankCursor:
            self.w.setCursor(Qt.BlankCursor)                # a console look: no mouse pointer while on the pad
        self.w.command(name)

    def key_action(self, key) -> str | None:
        """While Steam drives a Steam controller as keyboard + mouse (its Desktop Configuration), the keys mean that
        controller's buttons — e.g. B, Y and the bumpers send Space, Page Down, Ctrl and Alt on the original Steam
        Controller: read as B / Y (Manage) / tabs, not as a keyboard would. Which key is which button comes from
        Steam's own configuration (steam_input). None for any other key (and without a Steam controller)."""
        return self.w.pads.steam_key(int(key))

    def keys_from_a_pad(self) -> bool:
        """Do the keys reaching the on-screen keyboard come from a controller? (A Steam controller is connected, or
        nothing has been typed on a real keyboard into it.)"""
        return self.w.pads.steam_as_keys() or not getattr(self.w.keyboard, "typed", False)
