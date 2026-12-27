"""The Settings page's building blocks: a switch, a row (name, one line on what it does, the control) and a card of
rows that "Find a setting" can narrow down."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QCheckBox, QComboBox, QFrame, QHBoxLayout, QSpinBox, QVBoxLayout, QWidget

from ezgd.ui import theme
from ezgd.ui.widgets.common import card, label

SPEEDS = [0, 1024, 2560, 5120, 10240, 25600, 51200, 102400]            # KiB/s; 0 = no limit


def speed_text(kbps: int) -> str:
    return "No limit" if not kbps else f"{round(kbps / 1024, 2):g} MB/s" if kbps >= 100 else f"{kbps} KB/s"


class NoWheel(QObject):
    """The mouse wheel scrolls the page, never the value under the pointer: turning it over a number, a list or a
    slider changed that setting without anyone noticing."""

    def eventFilter(self, obj, ev) -> bool:                                # noqa: N802 (Qt API)
        if ev.type() == QEvent.Wheel:
            ev.ignore()                                                    # → the scroll area
            return True
        return False


class Switch(QCheckBox):
    """An on/off switch (a check box in every other way)."""

    W, H = 44, 24

    def __init__(self, name: str = ""):
        super().__init__()
        self.setAccessibleName(name)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(self.W + 4, self.H + 4)

    def sizeHint(self) -> QSize:                                            # noqa: N802
        return QSize(self.W + 4, self.H + 4)

    def hitButton(self, pos) -> bool:                                       # noqa: N802
        return self.rect().contains(pos)

    def paintEvent(self, _e) -> None:                                       # noqa: N802
        c = theme.CURRENT
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(0.4)
        r = QRectF(2, 2, self.W, self.H)
        on = self.isChecked()
        if self.hasFocus():
            p.setPen(QPen(QColor(c.text), 1.5))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(r.adjusted(-1, -1, 1, 1), self.H / 2 + 1, self.H / 2 + 1)
        p.setPen(QPen(QColor(c.accent if on else c.muted), 1))
        p.setBrush(QColor(c.accent) if on else QColor(c.bg3))
        p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), self.H / 2, self.H / 2)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#ffffff") if on else QColor(c.muted))
        p.drawEllipse(QPointF(r.right() - self.H / 2 if on else r.left() + self.H / 2, r.center().y()), 8, 8)
        p.end()


def _arrow(p: QPainter, x: float, y: float, d: int, color: str) -> None:
    p.setPen(QPen(QColor(color), 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.drawPolyline([QPointF(x - 3.5, y - 1.8 * d), QPointF(x, y + 1.8 * d), QPointF(x + 3.5, y - 1.8 * d)])


class Choice(QComboBox):
    """A list to choose from, with the arrow that says so (the app's style leaves Qt's out)."""

    other = staticmethod(str)              # how a value that is not in the list is written when it is set

    def show_value(self, v) -> None:
        if self.findData(v) < 0:                        # set in couch mode or by config.toml: not one of the choices
            self.addItem(self.other(v), v)
        self.setCurrentIndex(self.findData(v))

    def paintEvent(self, e) -> None:                                        # noqa: N802
        super().paintEvent(e)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(0.4)
        _arrow(p, self.width() - 16, self.height() / 2, 1, theme.CURRENT.muted)
        p.end()


class SpeedLimit(Choice):
    """One limit for all downloads, direct ones and torrents alike."""

    other = staticmethod(speed_text)
    MIXED = "Different limits (Advanced)"

    def __init__(self, on_pick):
        super().__init__()
        for k in SPEEDS:
            self.addItem(speed_text(k), k)
        self.currentIndexChanged.connect(lambda _i: None if self.currentData() is None else on_pick(self.currentData()))

    def show_limits(self, direct: int, torrent: int) -> None:
        self.blockSignals(True)
        mixed = self.findText(self.MIXED)
        if direct != torrent:
            if mixed < 0:
                self.addItem(self.MIXED, None)
                mixed = self.count() - 1
            self.setCurrentIndex(mixed)
        else:
            if mixed >= 0:
                self.removeItem(mixed)
            self.show_value(direct)
        self.blockSignals(False)
        self.update()


class Number(QSpinBox):
    """A number to type, or to change with the arrows at its right end (drawn: see Choice)."""

    def __init__(self):
        super().__init__()
        self.lineEdit().setTextMargins(8, 0, 0, 0)               # (Qt ignores a spin box's horizontal padding)
        self.setKeyboardTracking(False)                          # a typed number counts once it is complete

    def paintEvent(self, e) -> None:                                        # noqa: N802
        super().paintEvent(e)
        from PySide6.QtWidgets import QStyle, QStyleOptionSpinBox
        o = QStyleOptionSpinBox()
        self.initStyleOption(o)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(0.4)
        for part, d in ((QStyle.SC_SpinBoxUp, -1), (QStyle.SC_SpinBoxDown, 1)):
            r = self.style().subControlRect(QStyle.CC_SpinBox, o, part, self)       # (where a click counts)
            _arrow(p, r.center().x() + 0.5, r.center().y() - 2 * d + 0.5, d, theme.CURRENT.muted)
        p.end()


def words_of(w: QWidget) -> str:
    """Everything a widget says: labels, buttons, choices and tooltips (for Find a setting)."""
    parts = []
    for x in [w] + w.findChildren(QWidget):
        for attr in ("text", "placeholderText", "toolTip", "accessibleName"):
            fn = getattr(x, attr, None)
            if callable(fn):
                try:
                    parts.append(str(fn()))
                except TypeError:
                    pass
        if isinstance(x, QComboBox):
            parts += [x.itemText(i) for i in range(x.count())]
    return " ".join(parts).casefold()


class SettingRow(QFrame):
    """Name and explanation on the left, the control on the right (``wide``: under them, over the whole width).
    A click anywhere on a switch's row flips it."""

    def __init__(self, title: str = "", text: str = "", control: QWidget | None = None, tip: str = "",
                 wide: bool = False, extra: str = ""):
        super().__init__()
        self.setObjectName("settingRow")
        self.control = control
        self.extra = extra.casefold()                   # other words this setting is looked for with
        lay = (QVBoxLayout if wide else QHBoxLayout)(self)
        lay.setContentsMargins(0, 11, 0, 11)
        lay.setSpacing(8 if wide else 18)
        self.title = label(title, "setting", wrap=True)
        self.text = label(self._plain(text), "small", wrap=True)
        if title or text:
            left = QVBoxLayout()
            left.setSpacing(3)
            if title:
                left.addWidget(self.title)
            left.addWidget(self.text)
            self.text.setVisible(bool(text))
            lay.addLayout(left, 0 if wide else 1)
        if control is not None:
            lay.addWidget(control, 0 if wide or title or text else 1, Qt.Alignment() if wide or not (title or text)
                          else Qt.AlignRight | Qt.AlignVCenter)
        if tip:
            self.setToolTip(tip)
        if isinstance(control, Switch):
            self.setCursor(Qt.PointingHandCursor)

    def set_text(self, text: str) -> None:
        self.text.setText(self._plain(text))
        self.text.setVisible(bool(text))

    @staticmethod
    def _plain(text: str) -> str:
        """One short line stands without its full stop."""
        return text[:-1] if text.endswith(".") and text.count(".") == 1 and len(text) < 90 else text

    def mousePressEvent(self, e) -> None:                                    # noqa: N802
        if isinstance(self.control, Switch) and e.button() == Qt.LeftButton:
            e.accept()
        else:
            super().mousePressEvent(e)

    def mouseReleaseEvent(self, e) -> None:                                  # noqa: N802
        if isinstance(self.control, Switch) and e.button() == Qt.LeftButton and self.isEnabled() \
                and self.rect().contains(e.position().toPoint()):
            self.control.click()
        else:
            super().mouseReleaseEvent(e)

    def says(self) -> str:
        return words_of(self) + " " + self.extra


class Section(QFrame):
    """Rows under one heading, in a card of their own (``framed``) or inside another one. ``place``: the topic it is in,
    named while search results are shown."""

    topic = ""

    def __init__(self, title: str, text: str = "", place: str = "", framed: bool = True):
        super().__init__()
        frame, self.lay = card(margins=(20, 16, 20, 8) if framed else (0, 0, 0, 0), spacing=0)
        if not framed:
            frame.setObjectName("plain")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(frame)
        self.setObjectName("settingSection")
        self.place = place
        self.head = f"{place} {title} {text}".casefold()
        self.rows: list[SettingRow] = []
        self.place_label = label(place, "small")
        self.place_label.hide()
        self.lay.addWidget(self.place_label)
        self.lay.addWidget(label(title, "h2" if framed else "h3"))
        if text:
            self.lay.addSpacing(3)
            self.lay.addWidget(label(text, "small", wrap=True))
        self.lay.addSpacing(4)

    def add(self, row: SettingRow) -> SettingRow:
        self.rows.append(row)
        self.lay.addWidget(row)
        self._lines()
        return row

    def narrow(self, words: list[str], without=()) -> bool:
        """Show the rows that say these words (the heading's count too, but one must be the row's own); all rows
        when only the heading says them, or without words. ``without``: rows left out. False when nothing is left."""
        hits = []
        for r in self.rows:
            said = r.says()
            hits.append(any(w in said for w in words) and all(w in said or w in self.head for w in words))
        whole = not any(hits) and all(w in self.head for w in words)
        for r, hit in zip(self.rows, hits):
            r.setVisible((whole or hit) and r not in without)
        self._lines()
        return any(not r.isHidden() for r in self.rows)

    def _lines(self) -> None:
        """A thin line between the rows that are shown."""
        first = True
        for r in self.rows:
            if r.isHidden():
                continue
            if r.property("first") != first:
                r.setProperty("first", first)
                r.style().unpolish(r)
                r.style().polish(r)
            first = False
