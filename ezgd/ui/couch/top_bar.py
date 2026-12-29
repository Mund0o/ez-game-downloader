"""The bar at the top: tabs, clock, what is downloading, and the ✕."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QFontMetrics, QLinearGradient, QPainter, QPainterPath, QPen

from ezgd.ui import theme
from ezgd.ui.couch.part import CouchPart
from ezgd.ui.couch.words import clock_text, TABS, X_INDEX

if TYPE_CHECKING:
    from ezgd.ui.couch.window import CouchWindow


class TopBar(CouchPart):
    def __init__(self, w: CouchWindow):
        super().__init__(w)
        self.tab_fit: dict[tuple, tuple[float, bool]] = {}

    def drop_caches(self) -> None:
        self.tab_fit.clear()

    def repaint(self) -> None:
        self.w.frames.update_area(QRectF(0, 0, self.w.width(), 100 * self.w._s()))

    def status(self) -> str:
        browsing = [d for d in self.w.downloads_tab.browser_downloads if d.get("state") == "downloading"]
        if not (int(self.w.downloads_tab.summary.get("active") or 0)
                + int(self.w.downloads_tab.summary.get("extracting") or 0) + len(browsing)):
            return ""
        from ezgd.core.fsutil import format_speed
        speed = (self.w.downloads_tab.summary.get("speed") or 0) + sum(d.get("speed") or 0 for d in browsing)
        return f"↓ {format_speed(speed)}" if self.w.downloads_tab.summary.get("active") or browsing else "Installing…"

    def _focused(self, i: int) -> bool:
        w = self.w
        return w.zone == "top" and w.top_index == i and w.overlay is None and w.keyboard is None

    def paint(self, p: QPainter) -> None:
        s, W = self.w._s(), self.w.width()
        idle = self.w.overlay is None and self.w.keyboard is None
        r = self.x_rect()
        hot = (self.w.zone == "top" and self.w.top_index == X_INDEX and idle) or \
            r.contains(QPointF(self.w.mapFromGlobal(self.w.cursor().pos())))
        key = ("top", W, round(s, 3), self.w.tab, self.w.top_index if self.w.zone == "top" and idle else -1,
               clock_text(), self.status(), hot, theme.CURRENT.accent, theme.CURRENT.danger)
        self.w.frames.blit(p, 0, 0, key, W, 124 * s, lambda q: self._draw_top(q, hot))

    def _draw_top(self, p: QPainter, hot: bool) -> None:
        s, W = self.w._s(), self.w.width()
        h = 96 * s
        bar = QLinearGradient(0, 0, 0, h)
        bar.setColorAt(0, QColor(0, 0, 0, 160))
        bar.setColorAt(1, QColor(0, 0, 0, 0))
        p.fillRect(QRectF(0, 0, W, h), QBrush(bar))
        x = 56 * s
        p.setPen(QColor(theme.CURRENT.accent))
        p.setFont(self.w._font(26 * s, 800))
        p.drawText(QRectF(x, 0, 400 * s, h), Qt.AlignVCenter | Qt.AlignLeft, "EZ")
        x += QFontMetrics(p.font()).horizontalAdvance("EZ ") + 2 * s
        p.setPen(QColor("white"))
        p.drawText(QRectF(x, 0, 400 * s, h), Qt.AlignVCenter | Qt.AlignLeft, "GAMES")
        x += QFontMetrics(p.font()).horizontalAdvance("GAMES") + 56 * s
        right = W - 120 * s
        clock = clock_text()
        p.setFont(self.w._font(22 * s, 600))
        cw = QFontMetrics(p.font()).horizontalAdvance(clock)
        status = self.status()
        p.setFont(self.w._font(17 * s, 600))
        sw = QFontMetrics(p.font()).horizontalAdvance(status) + 28 * s if status else 0
        # tabs: as big as fits between the logo and the clock (on a small window the clock makes room)
        fpx, fits = self._fit_tabs(right - cw - sw - 30 * s - x, s)
        if not fits:
            clock, status = "", ""
            fpx, _ = self._fit_tabs(right - x, s)
        f = self.w._font(fpx, 700)
        fm = QFontMetrics(f)
        p.setFont(f)
        gap = fpx * 1.9
        for i, name in enumerate(TABS):
            tw = fm.horizontalAdvance(name)
            r = QRectF(x - fpx * 0.75, h / 2 - fpx * 1.25, tw + fpx * 1.5, fpx * 2.5)
            focused = self._focused(i)
            selected = self.w.tab == i
            if focused:
                path = QPainterPath()
                path.addRoundedRect(r, r.height() / 2, r.height() / 2)
                p.fillPath(path, QColor(255, 255, 255, 235))
                p.setPen(QColor(10, 12, 18))
            else:
                p.setPen(QColor(255, 255, 255, 255 if selected else 150))
            p.drawText(r, Qt.AlignCenter, name)
            if selected and not focused:
                p.fillRect(QRectF(x, r.bottom() - 2 * s, tw, 3 * s), QColor(theme.CURRENT.accent))
            self.w._hit.append((r, "tab", i))
            x += tw + gap
        # right side: downloads, clock, the ✕
        p.setFont(self.w._font(22 * s, 600))
        p.setPen(QColor(255, 255, 255, 220))
        if clock:
            p.drawText(QRectF(right - cw, 0, cw, h), Qt.AlignVCenter | Qt.AlignRight, clock)
        if status:
            p.setFont(self.w._font(17 * s, 600))
            tw = QFontMetrics(p.font()).horizontalAdvance(status)
            p.setPen(QColor(theme.CURRENT.success))
            p.drawText(QRectF(right - cw - 28 * s - tw, 0, tw, h), Qt.AlignVCenter | Qt.AlignRight, status)
        self.paint_x(p, hot)

    def _fit_tabs(self, avail: float, s: float) -> tuple[float, bool]:
        """The biggest tab font that fits ``avail``, and whether even the smallest one fits."""
        fit_key = (round(avail), round(s, 3))
        got = self.tab_fit.get(fit_key)
        if got is None:
            fpx = 21 * s
            while True:
                fm = QFontMetrics(self.w._font(fpx, 700))
                need = sum(fm.horizontalAdvance(n) for n in TABS) + (len(TABS) - 1) * fpx * 1.9
                if need <= avail or fpx <= 11:
                    break
                fpx -= 1
            got = self.tab_fit[fit_key] = (fpx, need <= avail)
        return got

    def x_rect(self) -> QRectF:
        s = self.w._s()
        r = 34 * s
        c = QPointF(self.w.width() - 62 * s, 48 * s)
        return QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r)

    def paint_x(self, p: QPainter, hot: bool | None = None) -> None:
        s = self.w._s()
        r = self.x_rect()
        focused = self._focused(X_INDEX)
        if hot is None:
            hot = focused or r.contains(QPointF(self.w.mapFromGlobal(self.w.cursor().pos())))
        if hot:
            for k in range(4, 0, -1):                       # glow
                g = QColor(theme.CURRENT.danger)
                g.setAlpha(28)
                p.setPen(Qt.NoPen)
                p.setBrush(g)
                p.drawEllipse(r.adjusted(-k * 4 * s, -k * 4 * s, k * 4 * s, k * 4 * s))
        p.setPen(QPen(QColor(255, 255, 255, 230 if hot else 120), 2 * s))
        p.setBrush(QColor(theme.CURRENT.danger) if hot else QColor(20, 22, 30, 200))
        p.drawEllipse(r)
        pen = QPen(QColor("white"), 5 * s)
        pen.setCapStyle(Qt.RoundCap)
        p.setPen(pen)
        k = r.width() * 0.22
        c = r.center()
        p.drawLine(QPointF(c.x() - k, c.y() - k), QPointF(c.x() + k, c.y() + k))
        p.drawLine(QPointF(c.x() + k, c.y() - k), QPointF(c.x() - k, c.y() + k))
        p.setBrush(Qt.NoBrush)
        self.w._hit.append((r.adjusted(-6 * s, -6 * s, 6 * s, 6 * s), "x", X_INDEX))
        if focused:
            p.setPen(QColor(255, 255, 255, 230))
            p.setFont(self.w._font(15 * s, 700))
            p.drawText(QRectF(r.left() - 160 * s, r.bottom() + 4 * s, r.width() + 160 * s, 24 * s),
                       Qt.AlignRight | Qt.AlignVCenter, "Leave couch mode")
