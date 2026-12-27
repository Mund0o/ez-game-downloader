"""A site as a button, in the site's own colour: the same dot and colour as on the game cards."""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QPushButton, QSizePolicy

from ezgd.ui import theme


class SourcePill(QPushButton):
    def __init__(self, sid: str, name: str, strong: bool = False):
        """``strong``: the chosen one is filled with its colour (one of several is being looked at)."""
        super().__init__(f"     {name}")
        self.sid = sid
        self.color = theme.SOURCE_COLORS.get(sid, theme.CURRENT.accent)
        self.setProperty("variant", "source")
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        if strong:
            back = theme.mix(self.color, theme.CURRENT.bg0, 0.26)
            self.setStyleSheet(f"QPushButton:checked {{ background: {back}; border-color: {self.color}; color: {self.color}; }}")

    def paintEvent(self, e) -> None:                                             # noqa: N802
        super().paintEvent(e)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(self.color if self.isChecked() else theme.mix(self.color, theme.CURRENT.bg0, 0.35)))
        p.drawEllipse(QRectF(15, self.height() / 2 - 4, 8, 8))
        p.end()
