"""The sidebar's download box, in three steps: a small bar; with the mouse on it, a little more; a click opens
Downloads with everything there is to know."""

from __future__ import annotations

from PySide6.QtCore import QEasingCurve, Qt, QVariantAnimation, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QProgressBar, QVBoxLayout, QWidget

from ezgd.core.fsutil import format_speed
from ezgd.ui.download_text import left_text
from ezgd.ui.widgets.common import button, label
from ezgd.ui.widgets.common import ElidedLabel


class DownloadBox(QWidget):
    """Keeps the small box's place in the sidebar; the box itself grows upwards over what is above it."""

    opened = Signal(object)                 # the download shown (see download_text.main_download), or None
    pause = Signal(object)

    SMALL, LARGE = 46, 102

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setFixedHeight(self.SMALL)
        self.now: dict | None = None
        self.narrow = False
        self.reduce_motion = False
        self.box = QFrame(parent)
        self.box.setObjectName("downloadBox")
        self.box.setCursor(Qt.PointingHandCursor)
        self.box.setAccessibleName("Downloads")
        self.box.installEventFilter(self)
        lay = QVBoxLayout(self.box)
        lay.setContentsMargins(12, 7, 12, 7)
        lay.setSpacing(6)
        top = QHBoxLayout()
        top.setSpacing(8)
        self.name = ElidedLabel("No downloads", parent=self.box)
        self.name.setStyleSheet("font-weight: 600; font-size: 9.4pt;")
        self.percent = label("")
        self.percent.setStyleSheet("font-size: 9.4pt;")
        top.addWidget(self.name, 1)
        top.addWidget(self.percent)
        lay.addLayout(top)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setFixedHeight(6)
        self.bar.setTextVisible(False)
        lay.addWidget(self.bar)
        self.more = QWidget()
        ml = QVBoxLayout(self.more)
        ml.setContentsMargins(0, 2, 0, 0)
        ml.setSpacing(6)
        self.info = ElidedLabel("", "small", self.more)
        ml.addWidget(self.info)
        row = QHBoxLayout()
        self.pause_btn = button("Pause", on_click=lambda: self.pause.emit(self.now))
        self.pause_btn.setStyleSheet("padding: 4px 13px;")
        row.addWidget(self.pause_btn)
        row.addWidget(label("Click for all", "small"), 1)
        ml.addLayout(row)
        lay.addWidget(self.more)
        lay.addStretch(1)
        self.more.hide()
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(150)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(lambda v: self._place(int(v)))
        self._height = self.SMALL

    # ------------------------------------------------------------ content
    def show_download(self, now: dict | None, note: str = "", others: int = 0) -> None:
        """``note``: why nothing moves, when something is to be said (waits for its hours, …)."""
        self.now = now
        text = "No downloads" if now is None else now["title"]
        share = 0.0 if now is None else now["progress"]
        self.percent.setText("" if now is None else f"{share * 100:.0f}%")
        self.name.setText(text)
        self.bar.setVisible(now is not None)
        self._margins()
        self.box.setVisible(now is not None or not self.narrow)
        self.bar.setValue(int(share * 1000))
        state = "paused" if now is not None and now["state"] in ("waiting", "paused") else ""
        if self.bar.property("state") != state:
            self.bar.setProperty("state", state)
            self.bar.style().unpolish(self.bar)
            self.bar.style().polish(self.bar)
        if now is None:
            info = ""
        elif now["state"] == "running" and now["speed"]:
            info = ", ".join(x for x in (format_speed(now["speed"]), left_text(now["eta"])) if x)
        else:
            info = note or now["line"]
        self.info.setText(info)
        self.pause_btn.setVisible(now is not None and now["state"] != "unpacking")
        self.pause_btn.setText("Resume" if now is not None and now["state"] == "paused" else "Pause")
        self.box.setToolTip(f"{text}\n{info}" if self.narrow and now is not None else "")
        if others > 0 and now is not None:
            self.info.setText(f"{info}, {others} more" if info else f"{others} more")
        if now is None:
            self._open(False)

    def set_narrow(self, on: bool) -> None:
        self.narrow = on
        self.name.setVisible(not on)
        self.box.setVisible(self.now is not None or not on)
        self._margins()
        self._open(False)

    def _margins(self) -> None:
        side = 6 if self.narrow else 12
        self.box.layout().setContentsMargins(side, 7 if self.now is not None else 13, side, 7)

    # ------------------------------------------------------------ growing
    def _open(self, on: bool) -> None:
        on = on and self.now is not None and not self.narrow
        end = self.LARGE if on else self.SMALL
        if self.box.property("open") != on:
            self.box.setProperty("open", on)
            self.box.style().unpolish(self.box)
            self.box.style().polish(self.box)
        self.more.setVisible(on)
        self._anim.stop()
        if self.reduce_motion or not self.isVisible():
            self._place(end)
        elif self._height != end:
            self._anim.setStartValue(self._height)
            self._anim.setEndValue(end)
            self._anim.start()

    def _place(self, height: int | None = None) -> None:
        self._height = height or self._height
        g = self.geometry()
        self.box.setGeometry(g.x(), g.bottom() + 1 - self._height, g.width(), self._height)
        self.box.raise_()

    def resizeEvent(self, e) -> None:                                         # noqa: N802
        super().resizeEvent(e)
        self._place()

    def moveEvent(self, e) -> None:                                           # noqa: N802
        super().moveEvent(e)
        self._place()

    def eventFilter(self, obj, e) -> bool:                                    # noqa: N802
        from PySide6.QtCore import QEvent
        if e.type() == QEvent.Enter:
            self._open(True)
        elif e.type() == QEvent.Leave:
            self._open(False)
        elif e.type() == QEvent.MouseButtonRelease and e.button() == Qt.LeftButton and \
                self.box.rect().contains(e.position().toPoint()):
            self.opened.emit(self.now)
            return True
        return False
