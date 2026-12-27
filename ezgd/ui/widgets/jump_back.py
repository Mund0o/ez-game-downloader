"""Home's "Jump back in": the games played last, with how long they were played."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from ezgd.ui import theme
from ezgd.ui.widgets.picture import draw_initials, fitted

GAP = 12
TEXT = 48


def played_text(seconds: int) -> str:
    if seconds < 60:
        return f"{int(seconds)} sec" if seconds else "Not played long"
    h, m = divmod(int(seconds) // 60, 60)
    return f"{h} h {m} min" if h else f"{m} min"


def last_played(entries, count: int = 6) -> list:
    """The games to offer again: played, still there, not hidden; the last one first."""
    played = [e for e in entries if e.last_played_at and not e.hidden and str(e.status) == "installed"]
    return sorted(played, key=lambda e: -e.last_played_at)[:count]


class JumpBack(QWidget):
    opened = Signal(int)                      # a game's number in the Library

    def __init__(self, covers, parent: QWidget | None = None):
        super().__init__(parent)
        self.covers = covers
        self.entries: list = []
        self._hover = -1
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        covers.ready.connect(lambda url: self.update() if any(e.cover_url == url for e in self.entries) else None)
        self._fit()

    def set_entries(self, entries) -> None:
        self.entries = last_played(entries)
        self._fit()
        self.update()

    def columns(self) -> int:
        return max(2, min(6, (self.width() + GAP) // (176 + GAP)))

    def _tiles(self) -> list[tuple[object, QRectF]]:
        n = self.columns()
        w = (self.width() - (n - 1) * GAP) // n
        return [(e, QRectF(i * (w + GAP), 0, w, round(w * 0.5625))) for i, e in enumerate(self.entries[:n])]

    def _fit(self) -> None:
        n = self.columns()
        self.setFixedHeight(round((self.width() - (n - 1) * GAP) // n * 0.5625) + TEXT if self.entries else 60)

    def resizeEvent(self, e) -> None:                                            # noqa: N802
        super().resizeEvent(e)
        self._fit()

    def _at(self, pos) -> int:
        return next((i for i, (_e, r) in enumerate(self._tiles()) if r.adjusted(0, 0, 0, TEXT).contains(pos)), -1)

    def mouseMoveEvent(self, e) -> None:                                         # noqa: N802
        i = self._at(e.position())
        if i != self._hover:
            self._hover = i
            self.setCursor(Qt.PointingHandCursor if i >= 0 else Qt.ArrowCursor)
            self.setToolTip(self.entries[i].title if i >= 0 else "")
            self.update()

    def leaveEvent(self, _e) -> None:                                            # noqa: N802
        self._hover = -1
        self.update()

    def mouseReleaseEvent(self, e) -> None:                                      # noqa: N802
        i = self._at(e.position())
        if e.button() == Qt.LeftButton and i >= 0:
            self.opened.emit(self.entries[i].id)

    def paintEvent(self, _e) -> None:                                            # noqa: N802
        pal, dpr = theme.CURRENT, self.devicePixelRatioF()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if not self.entries:
            p.setPen(QColor(pal.muted))
            p.drawText(self.rect(), Qt.AlignLeft | Qt.AlignVCenter, "Games you play show up here.")
        for i, (e, r) in enumerate(self._tiles()):
            w, h = round(r.width()), round(r.height())
            pm = self.covers.variant(e.cover_url, ("fit", e.cover_url, w, h, dpr, 8),
                                     lambda img, w=w, h=h: fitted(img, w, h, dpr, 8)) if e.cover_url else None
            if pm is not None:
                p.drawPixmap(r.topLeft(), pm)
            else:
                draw_initials(p, r, e.title, self.font())
            if i == self._hover:
                p.setPen(QPen(QColor(pal.accent), 1.5))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(r.adjusted(1, 1, -1, -1), 8, 8)
            f = QFont(self.font())
            f.setBold(True)
            p.setFont(f)
            p.setPen(QColor(pal.text))
            p.drawText(QRectF(r.left(), r.bottom() + 7, r.width(), 20), Qt.AlignLeft | Qt.AlignVCenter,
                       QFontMetrics(f).elidedText(e.title, Qt.ElideRight, w))
            f = QFont(self.font())
            f.setPointSizeF(9.2)
            p.setFont(f)
            p.setPen(QColor(pal.muted))
            p.drawText(QPointF(r.left(), r.bottom() + 42), played_text(e.playtime_seconds or 0))
        p.end()
