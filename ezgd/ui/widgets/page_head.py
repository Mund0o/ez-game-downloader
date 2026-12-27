"""The top line of a page: its name, what belongs to it, and room for the window's own buttons on the right. The empty
part of it moves the window, like a title bar."""

from __future__ import annotations

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QLineEdit, QSizePolicy, QWidget

from ezgd.ui import theme
from ezgd.ui.icons import icon
from ezgd.ui.titlebar import BTN_WIDTH, DragStrip
from ezgd.ui.widgets.common import ElidedLabel, label

SIDE = 24                              # a page's left and right margin
GAP = 14                               # between its boxes
WINDOW_BUTTONS = 3 * BTN_WIDTH


class SearchBox(QLineEdit):
    """The large search field with its magnifier."""

    def __init__(self, hint: str):
        super().__init__()
        self.setObjectName("search")
        self.setPlaceholderText(hint)
        self.setClearButtonEnabled(True)
        self.setFixedHeight(44)
        self._glass = QLabel(self)
        self._glass.setPixmap(icon("search", theme.CURRENT.muted, 18).pixmap(18, 18))
        self._glass.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._glass.move(14, 13)


class PageHead(DragStrip):
    def __init__(self, title: str = "", parent: QWidget | None = None):
        super().__init__(None, parent)
        self.setObjectName("pageHead")
        self.setFixedHeight(14 + 44 + 10)
        self.lay = QHBoxLayout(self)
        self.lay.setContentsMargins(SIDE, 14, WINDOW_BUTTONS, 10)
        self.lay.setSpacing(12)
        self.title = label(title, "title")
        self.title.setVisible(bool(title))
        self.lay.addWidget(self.title)

    def add(self, w: QWidget, stretch: int = 0) -> QWidget:
        self.lay.addWidget(w, stretch)
        return w

    def note(self, text: str = "") -> QLabel:
        """A quiet line next to the title; takes the room that is left."""
        n = ElidedLabel(text, "muted", self)
        n.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lay.addWidget(n, 1)
        return n

    def event(self, e) -> bool:                                              # noqa: N802
        if e.type() in (QEvent.Show, QEvent.ParentChange):
            self.win = self.window()                     # (the page is put into the window after it is built)
        return super().event(e)


class Heading(QWidget):
    """The accent mark and a name above a group of cards."""

    def __init__(self, title: str, note: str = "", parent: QWidget | None = None):
        super().__init__(parent)
        self.lay = QHBoxLayout(self)
        self.lay.setContentsMargins(0, 0, 0, 0)
        self.lay.setSpacing(11)
        mark = QFrame()
        mark.setObjectName("mark")
        mark.setFixedSize(4, 20)
        self.lay.addWidget(mark, 0, Qt.AlignVCenter)
        self.title = label(title, "h2")
        self.lay.addWidget(self.title, 0, Qt.AlignVCenter)
        self.note = ElidedLabel(note, "small", self)
        self.lay.addWidget(self.note, 1, Qt.AlignVCenter)
