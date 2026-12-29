"""The picture behind everything: it follows the focus once that rests."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QVariantAnimation
from PySide6.QtGui import QColor, QPainter

from ezgd.ui import theme
from ezgd.ui.couch.game_page import GamePage
from ezgd.ui.couch.part import CouchPart
from ezgd.ui.couch.words import T_HOME, T_LIBRARY

if TYPE_CHECKING:
    from ezgd.ui.couch.window import CouchWindow


class Backdrop(CouchPart):
    BG_REST = 0.25                        # seconds the focus rests on a game before the background follows it

    def __init__(self, w: CouchWindow):
        super().__init__(w)
        self.bg_cur: tuple | None = None        # (url, mode) of the background on screen
        self.bg_prev: tuple | None = None       # the one fading out
        self.bg_want: tuple | None = None       # where the focus is now (shown once it rests there)
        self._bg_want_at = 0.0
        self._bg_t = 1.0
        self.bg_va = QVariantAnimation(self.w)
        self.bg_va.setDuration(200)
        self.bg_va.valueChanged.connect(self._bg_value)

    def shut(self) -> None:
        self.bg_va.stop()

    def refresh(self) -> None:
        self._update_bg()
        self.w.update()

    def _bg_value(self, v) -> None:
        self._bg_t = float(v)
        self.w.update()

    def _bg_url(self) -> str | None:
        page = self.w.current_page()
        if page is not None:
            try:
                return page.background()
            except Exception:
                return None
        if self.w.tab in (T_HOME, T_LIBRARY):
            e = self.w._focused_entry()
            return self.w.covers.hero_url(e) if e is not None else None
        return None

    def _bg_mode(self) -> str:
        page = self.w.current_page()
        if page is None and self.w.tab == T_HOME:
            return "home"
        return "game" if isinstance(page, GamePage) else "dim"

    def _update_bg(self) -> None:
        """The background follows the focus; it changes (with a short fade) once its picture is ready."""
        self.w.update()

    def paint(self, p: QPainter) -> None:
        """One or two finished full-screen pixmaps (made by worker threads, see Images.layer) — no gradients or
        scaling here, so frames stay fast while the focus moves."""
        W, H = self.w.width(), self.w.height()
        want = (self._bg_url(), self._bg_mode())
        now = time.monotonic()
        if want != self.bg_want:                   # the focus moved: wait until it rests before changing
            self.bg_want, self._bg_want_at = want, now
        rested = now - self._bg_want_at >= self.BG_REST or self.bg_cur is None
        if want != self.bg_cur and not rested:
            self.w.frames.schedule(int((self.BG_REST - (now - self._bg_want_at)) * 1000) + 5)
        if want != self.bg_cur and rested and self.w.images.layer(want[0], W, H, want[1]) is not None:
            # the new background is ready: fade to it from what is on screen now
            self.bg_prev = self.bg_cur
            self.bg_cur = want
            if self.w.reduce_motion or self.bg_prev is None:
                self._bg_t = 1.0
            else:
                self._bg_t = 0.0
                self.bg_va.stop()
                self.bg_va.setStartValue(0.0)
                self.bg_va.setEndValue(1.0)
                self.bg_va.start()
        cur = self.w.images.layer(self.bg_cur[0], W, H, self.bg_cur[1]) if self.bg_cur else None
        prev = self.w.images.layer(self.bg_prev[0], W, H, self.bg_prev[1]) \
            if self.bg_prev and self._bg_t < 1.0 else None
        if cur is None and prev is None:
            p.fillRect(self.w.rect(), QColor(theme.CURRENT.bg0))
            return
        # the background is opaque: copied as it is, not blended (0.7 ms less per 4K frame)
        p.setCompositionMode(QPainter.CompositionMode_Source)
        p.drawImage(QPointF(0, 0), prev if prev is not None else cur)
        p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        if prev is not None and cur is not None:
            p.setOpacity(self._bg_t)
            p.drawImage(QPointF(0, 0), cur)
            p.setOpacity(1.0)
