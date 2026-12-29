"""Where couch mode's window goes: the screen, its size, and checking the desktop really did that."""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

from PySide6.QtCore import QRect, QTimer, Qt
from PySide6.QtWidgets import QApplication

from ezgd.ui.couch.part import CouchPart
from ezgd.ui.window_control import real_scale

if TYPE_CHECKING:
    from ezgd.ui.couch.window import CouchWindow

log = logging.getLogger(__name__)


def on_wayland() -> bool:
    return QApplication.platformName().startswith("wayland")


class Placing(CouchPart):
    def __init__(self, w: CouchWindow):
        super().__init__(w)
        self.move_tries: dict[str, int] = {}           # screen name → attempts to move there (see _fit_screen)
        self.size_tries = 0                             # attempts to make a borderless / custom window its size

    def screen_changed(self, screen) -> None:
        if screen is not None:
            self.target_screen = screen
            self.target_name = screen.name()
            screen.geometryChanged.connect(lambda _g: self.fit())
            self.w.frames.set_pace(screen)
        self.fit()

    def real_scale(self, screen) -> float:
        return real_scale(screen, self.w)

    def live_target(self):
        """The screen couch mode was opened on — if it still exists. The desktop re-creates a monitor when its mode
        changes (a game switching resolution, the screen waking up): Qt then deletes the old QScreen, and using it
        crashed couch mode ("Internal C++ object (QScreen) already deleted", 2026-10-21). The same monitor under its
        new object is found by name."""
        import shiboken6
        old = getattr(self, "target_screen", None)
        if old is None:
            return None
        screens = QApplication.screens()
        if shiboken6.isValid(old) and old in screens:
            return old
        name = getattr(self, "target_name", "")
        found = next((x for x in screens if x.name() == name), None) if name else None
        if found is None and len(screens) == 1:
            found = screens[0]                       # (one monitor: it is that one, whatever its name)
        self.target_screen = found
        return found

    def display_target(self):
        """(screen, rectangle, mode) from the display settings: which screen, full screen / borderless / a custom
        size (given in the screen's real pixels — what people know as their resolution)."""
        st = self.actions.settings
        screens = QApplication.screens()
        name = st.get("couch_screen") or ""
        screen = next((x for x in screens if x.name() == name), None) or self.live_target() \
            or self.w.screen() or QApplication.primaryScreen()
        mode = st.get("couch_window") or "fullscreen"
        if mode == "borderless" and on_wayland():
            # Wayland's full screen *is* a borderless window over the whole monitor — and the only kind the window
            # manager always sizes to it: on a friend's KDE a borderless window kept the desktop window's size
            # (KWin answered 1811×1075 and ignored every request to fill the screen), full screen filled it
            mode = "fullscreen"
        geo = QRect(screen.geometry())
        px = self.custom_pixels() if mode == "custom" else None
        if px is not None:
            k = self.real_scale(screen)
            geo = QRect(geo.x(), geo.y(), min(geo.width(), max(640, round(px[0] / k))),
                        min(geo.height(), max(400, round(px[1] / k))))
        return screen, geo, mode

    def custom_pixels(self) -> tuple[int, int] | None:
        res = str(self.actions.settings.get("couch_resolution") or "")
        try:
            pw, ph = (int(v) for v in res.lower().split("x", 1))
        except ValueError:
            return None
        return (pw, ph) if pw > 0 and ph > 0 else None

    def place(self, win, wc=None) -> None:
        """Show ``win`` (couch mode or its browser) the way the display settings say.

        Full screen is asked of the window manager and its size is left to it: it knows the monitor's real size.
        (Couch mode used to set the size Qt reports for the screen as well — with fractional scaling that number
        can be wrong, so a correct full screen shrank a moment after opening.)"""
        screen, geo, mode = self.display_target()
        wayland = on_wayland()
        kwin = wc is not None and wc.kwin
        if mode == "borderless" and wayland and not kwin:
            mode = "fullscreen"         # no way to place a window here: Wayland's full screen *is* borderless
        frameless = bool(win.windowFlags() & Qt.FramelessWindowHint)
        if mode == "fullscreen":
            if frameless:
                win.setWindowFlag(Qt.FramelessWindowHint, False)
            if win.screen() is not screen:
                if wayland and win.isVisible():
                    # shown again on that screen: its full screen request names it. (Not showNormal() then
                    # showFullScreen(): on Wayland that leaves full screen and never asks for it again — the window
                    # ended up 800×500, tested on KWin; Qt sends only what differs from the compositor's last answer)
                    win.hide()
                elif win.isFullScreen():
                    win.showNormal()
                win.setScreen(screen)
            if not wayland and not win.isFullScreen():
                win.setGeometry(screen.geometry())   # X11 / Windows: on that monitor, its size, then full screen
            win.showFullScreen()
            if kwin and self.actions.settings.get("couch_screen"):
                # a chosen screen: KWin puts it there and makes it fill it (Wayland apps cannot pick a screen)
                QTimer.singleShot(150, win, lambda: wc.force_fullscreen(screen.name()))
        else:
            if win.isFullScreen():
                win.showNormal()
            if not frameless:
                win.setWindowFlag(Qt.FramelessWindowHint, True)
            win.setScreen(screen)
            win.setGeometry(geo)
            win.show()
            if kwin:                                  # KWin measures the monitor itself (the true size and scale)
                px = self.custom_pixels() if mode == "custom" else None
                if px is not None:
                    wc.place_pixels(px[0], px[1], screen.name())
                else:
                    wc.fill_screen(screen.name())
        log.info("couch mode display: %s (%dx%d, scale %.2f, window scale %.2f, %.0f Hz) on %s, %d screen(s); %s "
                 "%dx%d; desktop %s/%s, KWin control %s; screens: %s", screen.name(), screen.geometry().width(),
                 screen.geometry().height(), screen.devicePixelRatio(), self.real_scale(screen), screen.refreshRate(),
                 QApplication.platformName(), len(QApplication.screens()), mode, geo.width(), geo.height(),
                 os.environ.get("XDG_CURRENT_DESKTOP", "?"), os.environ.get("XDG_SESSION_TYPE", "?"),
                 "yes" if kwin else "no", ", ".join(f"{sc.name()} {sc.geometry().width()}x{sc.geometry().height()}"
                                                    f"+{sc.geometry().x()}+{sc.geometry().y()}"
                                                    for sc in QApplication.screens()))

    def fit(self) -> None:
        """Check couch mode is shown the way the display settings ask: full screen (the window manager decides the
        size — it is never overruled), on the screen chosen in Settings, or the borderless / custom window."""
        if self.w._exiting or not self.w.isVisible() or self.w.isMinimized():
            return
        target, want, mode = self.display_target()
        on = self.w.screen()
        log.info("couch mode: window %dx%d (scale %.2f, %s) on %s (%dx%d)", self.w.width(), self.w.height(),
                 self.w.devicePixelRatioF(), "full screen" if self.w.isFullScreen() else "windowed",
                 on.name() if on is not None else "?", on.geometry().width() if on else 0,
                 on.geometry().height() if on else 0)
        chosen = bool(self.actions.settings.get("couch_screen"))
        moved = chosen and target is not None and on is not None and target is not on
        if moved:                   # the compositor may refuse that screen: ask twice, then leave it where it is
            tries = self.move_tries.get(target.name(), 0)
            self.move_tries[target.name()] = tries + 1
            moved = tries < 2
        if mode == "fullscreen":
            g = on.geometry() if on is not None else None
            short = g is not None and (self.w.width() < g.width() * 0.92 or self.w.height() < g.height() * 0.92)
            if moved and self.w.wc.kwin:
                log.info("couch mode: on %s, not the chosen %s — KWin moves it", on.name(), target.name())
                self.w.wc.force_fullscreen(target.name())
                QTimer.singleShot(500, self.w, self.fit)
            elif moved or not self.w.isFullScreen():
                log.info("couch mode: %s; asking for full screen again", "on the wrong screen" if moved else
                         "not full screen")
                self.place(self.w, self.w.wc)
            elif short and self.size_tries < 2:
                self.size_tries += 1
                if not on_wayland():
                    log.warning("couch mode: full screen but only %dx%d of %dx%d — making it fill the screen",
                                self.w.width(), self.w.height(), g.width(), g.height())
                    self.w.showNormal()                   # X11: the window can set its own size
                    self.w.setGeometry(g)
                    self.w.showFullScreen()
                    QTimer.singleShot(500, self.w, self.fit)
                else:
                    # Wayland: a full-screen window's size is the compositor's answer, and nothing here argues
                    # with it — leaving full screen to ask again ended in an 800×500 window (tested on KWin), and
                    # filling it again only fought whatever had resized it (a friend's window-memory script: that
                    # one is kept away by couch mode's own app id, see OwnAppId). Said in the log, so it is known.
                    log.warning("couch mode: full screen but only %dx%d of %dx%d — something on this desktop "
                                "resized it (left as it is)", self.w.width(), self.w.height(), g.width(), g.height())
                    self.size_tries = 2
        elif self.w.isFullScreen() or moved:
            self.place(self.w, self.w.wc)
        elif self.w.wc.kwin and self.size_tries < 2 and (self.w.width() < want.width() * 0.92 or
                                                         self.w.height() < want.height() * 0.92):
            # borderless / custom: place_window asks KWin to size the window right after show() — before KWin has
            # mapped it, so the request found no window (a friend's borderless couch mode stayed 1811×1075, the
            # desktop window's size). By now it is mapped: ask again, then check.
            self.size_tries += 1
            log.warning("couch mode: %s window only %dx%d of %dx%d — asking KWin to size it", mode, self.w.width(),
                        self.w.height(), want.width(), want.height())
            px = self.custom_pixels() if mode == "custom" else None
            if px is not None:
                self.w.wc.place_pixels(px[0], px[1], target.name())
            else:
                self.w.wc.fill_screen(target.name())
            QTimer.singleShot(500, self.w, self.fit)
        self.w.frames.dirty = True
        self.w._request()

    def apply(self, revert: dict | None = None) -> None:
        """Display settings changed: show couch mode that way now. With ``revert`` (the previous values) ask
        "Keep these display settings?" and go back by itself after 15 seconds — a setting that does not suit the
        screen can never leave anyone stuck."""
        self.w.reduce_motion = bool(self.actions.settings.get("reduce_motion"))
        self.move_tries.clear()
        self.size_tries = 0
        self.place(self.w, self.w.wc)
        self.w.frames.set_pace(self.w.screen())
        QTimer.singleShot(400, self.w, self.fit)
        if revert is None:
            return
        left = [15]

        def keep() -> None:
            ticker.stop()
            self.w.menus.close()

        def undo() -> None:
            ticker.stop()
            self.w.menus.close()
            for k, v in revert.items():
                self.actions.settings[k] = v
                self.bridge.call(self.bridge.core.set_setting(k, v), None, lambda _e: None, owner=self.w)
            self.apply(None)
            self.w.toasts.show("Display settings put back", "", "info")

        def tick() -> None:
            left[0] -= 1
            if self.w.overlay is None or self.w.overlay.tag != "display":
                ticker.stop()
            elif left[0] <= 0:
                undo()
            else:
                self.w.overlay.text = f"Going back to the previous settings in {left[0]} s."
                self.w.update()
        ticker = QTimer(self.w)
        ticker.setInterval(1000)
        ticker.timeout.connect(tick)
        ticker.start()
        self.w.menus.show("Keep these display settings?", f"Going back to the previous settings in {left[0]} s.",
                          [("Keep", keep, "primary"), ("Go back", undo, "ghost")], cancel=undo, tag="display")
