"""The left side of the window: the pages, couch mode, notifications and the download box. In a small window it shows
only the icons."""

from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import QButtonGroup, QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from ezgd.ui import theme
from ezgd.ui.icons import app_icon, icon
from ezgd.ui.titlebar import DragStrip
from ezgd.ui.widgets.common import label
from ezgd.ui.widgets.download_box import DownloadBox

PAGES = [("home", "Home", "home"), ("games", "All Games", "grid"), ("wishlist", "Wishlist", "heart"),
         ("downloads", "Downloads", "download"), ("library", "Library", "library"), ("settings", "Settings", "settings")]


class NavButton(QPushButton):
    """A page's button, with a small number at its right end."""

    def __init__(self, text: str, icon_name: str):
        super().__init__()
        self.name, self.icon_name, self.note, self.narrow = text, icon_name, "", False
        self.setObjectName("nav")
        self.setIconSize(QSize(20, 20))
        self.setCursor(Qt.PointingHandCursor)
        self._show()

    def set_note(self, note: str, tip: str = "") -> None:
        """``tip``: what the number means."""
        if (note, tip) != (self.note, self._tip if self.note or tip else ""):
            self.note, self._tip = note, tip
            self._show()

    _tip = ""

    def set_narrow(self, on: bool) -> None:
        self.narrow = on
        self._show()

    def _show(self) -> None:
        self.setText("" if self.narrow else f"  {self.name}")
        said = f"{self.name}: {self._tip}" if self._tip else self.name
        self.setAccessibleName(said)
        self.setToolTip(said if self.narrow else self._tip)
        self.update()

    def paintEvent(self, e) -> None:                                           # noqa: N802
        super().paintEvent(e)
        if not self.note:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if self.narrow:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(theme.CURRENT.accent_hover))
            p.drawEllipse(QRectF(self.width() - 14, 7, 7, 7))
        else:
            f = QFont(self.font())
            f.setPointSizeF(9.0)
            p.setFont(f)
            p.setPen(QColor("#ffffff" if self.isChecked() else theme.CURRENT.muted))
            p.drawText(self.rect().adjusted(0, 0, -14, 0), Qt.AlignRight | Qt.AlignVCenter, self.note)
        p.end()


class Sidebar(QWidget):
    navigate = Signal(str)
    couch = Signal()
    notifications = Signal()

    WIDE, NARROW = 232, 68

    def __init__(self, window: QWidget):
        super().__init__()
        self.setObjectName("sidebar")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.narrow = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 14)
        lay.setSpacing(4)
        bar = DragStrip(window, self)
        bar.setObjectName("sidebarLogo")
        logo = QHBoxLayout(bar)
        logo.setContentsMargins(3, 6, 2, 6)
        logo.setSpacing(11)
        self.icon = label()
        self.icon.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.name = label("EZ Games", "logo")
        self.name.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        logo.addWidget(self.icon)
        logo.addWidget(self.name, 1)
        lay.addWidget(bar)
        lay.addSpacing(10)
        self.group = QButtonGroup(self)
        self.buttons: dict[str, NavButton] = {}
        for key, text, ic in PAGES:
            b = NavButton(text, ic)
            b.setCheckable(True)
            b.clicked.connect(lambda _=False, k=key: self.navigate.emit(k))
            self.group.addButton(b)
            self.buttons[key] = b
            lay.addWidget(b)
        lay.addStretch(1)
        self.couch_btn = QPushButton()
        self.couch_btn.setObjectName("couch")
        self.couch_btn.setIcon(icon("gamepad", "#ffffff"))
        self.couch_btn.setIconSize(QSize(22, 22))
        self.couch_btn.setCursor(Qt.PointingHandCursor)
        self.couch_btn.setAccessibleName("Couch mode")
        self.couch_btn.setToolTip("Full-screen library for the TV or a controller, like Steam's Big Picture (F11). "
                                  "The ✕ in its top-right corner brings you back.")
        self.couch_btn.clicked.connect(lambda _=False: self.couch.emit())
        lay.addWidget(self.couch_btn)
        lay.addSpacing(2)
        self.bell = NavButton("Notifications", "info")
        self.bell.clicked.connect(lambda _=False: self.notifications.emit())
        lay.addWidget(self.bell)
        lay.addSpacing(4)
        self.downloads = DownloadBox(self)
        lay.addWidget(self.downloads)
        self.refresh_icons()
        self.set_narrow(False)

    def refresh_icons(self) -> None:
        self.icon.setPixmap(app_icon().pixmap(30, 30))
        for b in (*self.buttons.values(), self.bell):
            b.setIcon(icon(b.icon_name, "#ffffff" if b.isChecked() else theme.CURRENT.muted))

    def show_page(self, key: str) -> None:
        for k, b in self.buttons.items():
            b.setChecked(k == key)
        self.refresh_icons()

    def set_narrow(self, on: bool) -> None:
        self.narrow = on
        self.setFixedWidth(self.NARROW if on else self.WIDE)
        self.layout().setContentsMargins(*((10, 10, 10, 14) if on else (14, 10, 14, 14)))
        self.name.setVisible(not on)
        self.couch_btn.setText("" if on else "  Couch mode")
        for b in (*self.buttons.values(), self.bell):
            b.set_narrow(on)
        self.downloads.set_narrow(on)
