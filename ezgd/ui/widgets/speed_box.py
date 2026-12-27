"""The top of the Downloads page: how fast it goes, the graph, the three things to choose, and why it is not faster."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QFrame, QHBoxLayout, QVBoxLayout, QWidget

from ezgd.core.when_done import CHOICES
from ezgd.ui import theme
from ezgd.ui.download_text import short_speed
from ezgd.ui.widgets.common import button, card, label
from ezgd.ui.widgets.setting_rows import Choice, NoWheel, SpeedLimit
from ezgd.ui.widgets.speed_graph import SpeedGraph

CALM = {"hours", "unpacking", "game"}               # nothing is wrong: blue; the others: amber


class _Key(QWidget):
    """The small mark that says which line of the graph a number belongs to."""

    def __init__(self, color: str, line: bool):
        super().__init__()
        self.color, self.line = color, line
        self.setFixedSize(12, 12)

    def paintEvent(self, _e) -> None:                                            # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(getattr(theme.CURRENT, self.color)))
        p.drawRoundedRect(QRectF(0, 4.5, 12, 3) if self.line else QRectF(0, 1, 12, 10), 1.5, 1.5)
        p.end()


class SpeedBox(QFrame):
    start_now = Signal()
    keep_on = Signal()                      # "Cancel": the computer is not to turn itself off
    limit_picked = Signal(int)
    at_once_picked = Signal(int)
    when_done_picked = Signal(str)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        frame, lay = card(margins=(18, 16, 18, 14), spacing=10)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(frame)
        top = QHBoxLayout()
        top.setSpacing(0)
        self.numbers = {}
        for key, name, color, line, tip in (
                ("net", "Internet", "accent", False, "What comes in, all downloads together"),
                ("write", "Disk write", "success", True, "What downloads and unpacking write to your disk"),
                ("read", "Disk read", "", False, "What unpacking and checking files read from your disk"),
                ("fastest", "Fastest download", "", False, "The fastest second since you opened the app")):
            col = QVBoxLayout()
            col.setSpacing(1)
            head = QHBoxLayout()
            head.setSpacing(7)
            if color:
                head.addWidget(_Key(color, line), 0, Qt.AlignVCenter)
            head.addWidget(label(name, "small"))
            head.addStretch(1)
            col.addLayout(head)
            n = label("0 MB/s", "number")
            n.setAccessibleName(name)
            n.setToolTip(tip)
            col.addWidget(n)
            col.addStretch(1)
            self.numbers[key] = n
            top.addLayout(col)
            top.addSpacing(34)
        top.addStretch(1)
        self._wheel = NoWheel(self)
        self.limit = SpeedLimit(self.limit_picked.emit)
        self.concurrency = Choice()
        self.concurrency.setToolTip("How many downloads run at the same time, the in-app browser's included. The others "
                                    "wait for their turn.")
        for n in range(1, 9):
            self.concurrency.addItem(str(n), n)
        self.concurrency.currentIndexChanged.connect(lambda _i: self.at_once_picked.emit(self.concurrency.currentData()))
        self.when_done = Choice()
        self.when_done.setToolTip("For this once: when everything is downloaded, unpacked and in your Library")
        for key, text in CHOICES.items():
            self.when_done.addItem(text, key)
        self.when_done.currentIndexChanged.connect(lambda _i: self.when_done_picked.emit(self.when_done.currentData()))
        for text, w, width in (("Speed limit", self.limit, 116), ("At once", self.concurrency, 62),
                               ("When all is done", self.when_done, 124)):
            w.setAccessibleName(text)
            w.setMinimumWidth(width)
            w.setFixedHeight(34)
            w.installEventFilter(self._wheel)
            col = QVBoxLayout()
            col.setSpacing(4)
            col.addWidget(label(text, "small"))
            col.addWidget(w)
            col.addStretch(1)
            top.addSpacing(14)
            top.addLayout(col)
        lay.addLayout(top)
        self.graph = SpeedGraph()
        lay.addWidget(self.graph)
        self.note = QWidget()
        nl = QHBoxLayout(self.note)
        nl.setContentsMargins(0, 0, 0, 0)
        nl.setSpacing(10)
        self.dot = label()
        self.dot.setFixedSize(9, 9)
        self.why = label("", wrap=True)
        self.why.setStyleSheet("font-weight: 600;")
        nl.addWidget(self.dot, 0, Qt.AlignVCenter)
        nl.addWidget(self.why, 1)
        self.act = button("", on_click=self._act)
        nl.addWidget(self.act)
        lay.addWidget(self.note)
        self.note.hide()
        self._note: tuple | None = None

    def _act(self) -> None:
        (self.keep_on if self._note and self._note[0] == "off" else self.start_now).emit()

    # ------------------------------------------------------------ content
    def load_settings(self, s: dict) -> None:
        self.limit.show_limits(int(s.get("http_speed_limit_kbps") or 0), int(s.get("torrent_download_limit_kbps") or 0))
        self.concurrency.blockSignals(True)
        self.concurrency.show_value(int(s.get("max_concurrent_downloads") or 1))
        self.concurrency.blockSignals(False)
        self.concurrency.update()

    def show_overview(self, o: dict) -> None:
        for key, w in self.numbers.items():
            text = short_speed(o[key])
            if w.text() != text:
                w.setText(text)
        self.graph.show_history(o["history"])
        done = o["when_done"]
        if self.when_done.currentData() != done["choice"] and not self.when_done.view().isVisible():
            self.when_done.blockSignals(True)
            self.when_done.show_value(done["choice"])
            self.when_done.blockSignals(False)
            self.when_done.update()
        why = o.get("reason")
        if done["seconds"] is not None:
            self._say(("off", countdown_text(done), theme.CURRENT.info, "Cancel"))
        elif why:
            self._say((why["kind"], why["text"], theme.CURRENT.info if why["kind"] in CALM else theme.CURRENT.warning,
                       "Start now" if why["kind"] == "hours" else ""))
        else:
            self._say(None)

    def _say(self, note: tuple | None) -> None:
        if note == self._note:
            return
        self._note = note
        self.note.setVisible(note is not None)
        if note is None:
            return
        _kind, text, color, act = note
        self.why.setText(text)
        self.dot.setStyleSheet(f"background: {color}; border-radius: 4px;")
        self.act.setText(act)
        self.act.setVisible(bool(act))

    def changeEvent(self, e) -> None:                                            # noqa: N802
        super().changeEvent(e)
        if e.type() == QEvent.StyleChange:
            self.graph.update()


def countdown_text(state: dict) -> str:
    what = {"sleep": "goes to sleep", "shutdown": "shuts down"}.get(state["choice"], "")
    return f"Everything is done. The computer {what} in {state['seconds']} seconds."
