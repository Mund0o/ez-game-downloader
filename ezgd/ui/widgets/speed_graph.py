"""The last two minutes of the internet (a filled area) and of what is written to the disk (a line), in one graph."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QSizePolicy, QWidget

from ezgd.ui import theme

MB = 1024 ** 2
STEPS = (1, 2, 4, 6, 10, 20, 40, 60, 80, 120, 160, 200, 300, 400, 600, 800, 1200, 2000, 4000, 8000)


def top_of(peak: float) -> int:
    """The graph's upper edge in MB/s: the next round number above the highest point, with a little air."""
    want = peak / MB * 1.08
    return next((s for s in STEPS if s >= want), STEPS[-1])


class SpeedGraph(QWidget):
    LEFT = 62                               # room for the numbers at its left

    def __init__(self, seconds: int = 120, parent: QWidget | None = None):
        super().__init__(parent)
        self.seconds = seconds
        self.history: list[tuple[float, float, float]] = []
        self.setFixedHeight(166)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setAccessibleName("Internet and disk write speed over the last two minutes")

    def show_history(self, history: list) -> None:
        if history != self.history:
            self.history = list(history)[-self.seconds:]
            if self.isVisible():
                self.update()

    def paintEvent(self, _e) -> None:                                           # noqa: N802
        pal = theme.CURRENT
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.LEFT, 9, self.width() - self.LEFT, self.height() - 18)
        top = top_of(max((max(a, b) for a, b, *_ in self.history), default=0.0))
        f = QFont(self.font())
        f.setPointSizeF(8.8)
        p.setFont(f)
        half = f"{top / 2:g}"
        for share, text in ((0.0, "0"), (0.5, half), (1.0, f"{top} MB/s")):
            y = r.bottom() - share * r.height()
            p.setPen(QPen(QColor(pal.border), 1))
            p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))
            p.setPen(QColor(pal.muted))
            p.drawText(QRectF(0, y - 9, self.LEFT - 8, 18), Qt.AlignRight | Qt.AlignVCenter, text)
        n = len(self.history)
        if n > 1:
            step = r.width() / (self.seconds - 1)
            x0 = r.right() - (n - 1) * step

            def line(i: int) -> list[QPointF]:
                return [QPointF(x0 + k * step, r.bottom() - min(1.0, h[i] / MB / top) * r.height())
                        for k, h in enumerate(self.history)]
            net = line(0)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(theme.mix(pal.accent, pal.bg2, 0.32)))
            p.drawPolygon(QPolygonF([QPointF(net[0].x(), r.bottom()), *net, QPointF(net[-1].x(), r.bottom())]))
            p.setBrush(Qt.NoBrush)
            for pts, color in ((net, pal.accent), (line(1), pal.success)):
                p.setPen(QPen(QColor(color), 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                p.drawPolyline(QPolygonF(pts))
        p.end()
