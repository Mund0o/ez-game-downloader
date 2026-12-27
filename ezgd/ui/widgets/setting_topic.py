"""One topic of the Advanced settings: a line that says what is in it, and opens in place."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from ezgd.ui import theme
from ezgd.ui.icons import icon
from ezgd.ui.widgets.common import ElidedLabel, hline, label


class TopicLine(QPushButton):
    def __init__(self, name: str, about: str, icon_name: str):
        super().__init__()
        self.setObjectName("topic")
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName(name)
        self.setAccessibleDescription(about)
        self.setFixedHeight(52)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 0, 10, 0)
        lay.setSpacing(12)
        mark = QLabel()
        mark.setPixmap(icon(icon_name, theme.CURRENT.muted, 18).pixmap(18, 18))
        self.arrow = QLabel()
        title = label(name, "setting")
        title.setFixedWidth(150)
        for w, stretch in ((mark, 0), (title, 0), (ElidedLabel(about, "small", self), 1), (self.arrow, 0)):
            w.setAttribute(Qt.WA_TransparentForMouseEvents)
            lay.addWidget(w, stretch)
        self.toggled.connect(self._turn)
        self._turn(False)

    def _turn(self, on: bool) -> None:
        self.arrow.setPixmap(icon("up" if on else "down", theme.CURRENT.muted, 16).pixmap(16, 16))

    def sizeHint(self) -> QSize:                                             # noqa: N802
        return QSize(300, 52)


class Topic(QWidget):
    def __init__(self, name: str, about: str, icon_name: str, first: bool):
        super().__init__()
        self.setObjectName("plain")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.rule = hline()
        self.rule.setVisible(not first)
        self._first = first
        self.line = TopicLine(name, about, icon_name)
        self.body = QWidget()
        self.body.setObjectName("plain")
        self.lay = QVBoxLayout(self.body)
        self.lay.setContentsMargins(38, 0, 10, 10)
        self.lay.setSpacing(14)
        for w in (self.rule, self.line, self.body):
            lay.addWidget(w)

    def show_as(self, opened: bool, results: bool) -> None:
        """``results``: Find a setting is used: only what matches, without the lines to open."""
        self.rule.setVisible(not results and not self._first)
        self.line.setVisible(not results)
        self.line.setChecked(opened)
        self.lay.setContentsMargins(0 if results else 38, 0, 0 if results else 10, 10)
        self.body.setVisible(opened or results)
