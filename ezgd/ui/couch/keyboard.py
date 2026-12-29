"""The on-screen keyboard."""

from __future__ import annotations

import time
from dataclasses import field
from typing import Callable

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QApplication

from ezgd.ui import theme
KEY_ROWS = ["1234567890", "qwertyuiop", "asdfghjkl'", "zxcvbnm-.:"]
SPECIAL = [("SPACE", 4), ("⌫", 2), ("CLEAR", 2), ("DONE", 2)]
# for launch options (MANGOHUD=1 %command% -dx11): a row of symbols and a shift key for capitals
SYMBOL_ROW = "=%_/+,\"!?~"
SYMBOL_SPECIAL = [("⇧", 2), ("SPACE", 3), ("⌫", 1), ("CLEAR", 2), ("DONE", 2)]


class Keyboard:
    """On-screen keyboard: D-pad to move, A types the key, and on every controller B is Backspace (closes it when
    empty), X / Y (□ / △) is Space and Start is Enter (Done / Send) — written along the keyboard's bottom. A real
    keyboard types into it too."""

    # the controller's shortcuts, as drawn along the keyboard (the last one is Enter: done_label)
    SHORTCUTS = (("b", "Backspace"), ("x", "Space"))

    def __init__(self, w, title: str, on_done: Callable[[str], None], text: str = "", done_label: str = "Search",
                 on_cancel: Callable[[], None] | None = None, symbols: bool = False, limit: int = 80):
        self.w = w
        self.title = title
        self.text = text
        self.on_done = on_done
        self.on_cancel = on_cancel
        self.done_label = done_label
        self.rows = KEY_ROWS + [SYMBOL_ROW] if symbols else KEY_ROWS
        self.special = SYMBOL_SPECIAL if symbols else SPECIAL
        self.shift = False                   # capitals (symbols keyboards only)
        self.typed = False                   # a real keyboard typed into it (then Enter / Esc mean done / close)
        self.limit = limit
        self.row, self.col = 1, 0

    def _row_len(self, r: int) -> int:
        return len(self.special) if r == len(self.rows) else len(self.rows[r])

    def command(self, name: str) -> None:
        n = len(self.rows) + 1
        if name == "up":
            self.row = max(0, self.row - 1)
            self.col = self._map_col(self.row + 1, self.row)
        elif name == "down":
            self.row = min(n - 1, self.row + 1)
            self.col = self._map_col(self.row - 1, self.row)
        elif name == "left":
            self.col = (self.col - 1) % self._row_len(self.row)
        elif name == "right":
            self.col = (self.col + 1) % self._row_len(self.row)
        elif name == "a":
            self.press(self.row, self.col)
        elif name == "b":
            if self.text:
                self.text = self.text[:-1]
            else:
                self.cancel()
        elif name == "x":
            self.type(" ")
        elif name == "start":
            self.done()
        # lb / rb / lt / rt / select / home: nothing while typing

    NAV_KEYS = {Qt.Key_Up: "up", Qt.Key_Down: "down", Qt.Key_Left: "left", Qt.Key_Right: "right"}

    def key(self, key: int, text: str, steam: str | None, from_pad: bool, repeat: bool = False,
            modifiers: Qt.KeyboardModifiers = Qt.NoModifier) -> str | None:
        """A key pressed while the keyboard is up (the windows that show it send every key here). ``steam``: the
        Steam controller button the key stands for (Steam sends its controller as keys outside games — its A is
        Enter, B Esc); ``from_pad``: the keys come from a controller. A held key repeats only moving and deleting.
        Returns the controller action it was (for the sounds), None when it typed or did nothing."""
        ctrl = bool(modifiers & Qt.ControlModifier)
        if (ctrl and key == Qt.Key_V) or (bool(modifiers & Qt.ShiftModifier) and key == Qt.Key_Insert):
            from PySide6.QtWidgets import QApplication
            clip = QApplication.clipboard()
            pasted = " ".join((clip.text() if clip is not None else "").splitlines())
            if pasted:
                self.typed = True
                self.type(pasted)
            return None
        if ctrl and key == Qt.Key_Backspace:
            import re
            self.typed = True
            self.text = re.sub(r"\S*\s*$", "", self.text)
            return None
        if ctrl and key in (Qt.Key_U, Qt.Key_Delete):
            self.typed = True
            self.text = ""
            return None
        nav = self.NAV_KEYS.get(key)
        name = nav or steam
        if name is None and from_pad and key in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Escape):
            # Enter is a pad's A (press the key in focus), Esc its B: Enter used to finish at once with an empty
            # box and Esc to close it, so not one letter could be typed (the Store, then the quick menu's chat)
            name = "b" if key == Qt.Key_Escape else "a"
        if name is not None:
            if repeat and name not in ("up", "down", "left", "right", "b"):
                return None
            if name in ("up", "down", "left", "right", "a", "b", "x", "start"):
                self.command(name)
                return name
            return None
        if key in (Qt.Key_Return, Qt.Key_Enter):
            if not repeat:
                self.done()
                return "start"
        elif key == Qt.Key_Escape:
            if not repeat:
                self.cancel()
        elif key in (Qt.Key_Backspace, Qt.Key_Delete):
            self.typed = True
            self.text = self.text[:-1]
        elif text and text.isprintable() and not (modifiers & (Qt.ControlModifier | Qt.AltModifier)):
            self.typed = True                            # letters from a real keyboard
            self.type(text)
        return None

    def _map_col(self, frm: int, to: int) -> int:
        """Keep the column roughly where it was when moving between the letter rows and the wide bottom row."""
        if frm == to:
            return self.col
        if to == len(self.rows):                         # into the bottom row
            unit = 0
            for k, (_lbl, wdt) in enumerate(self.special):
                unit += wdt
                if self.col < unit:
                    return k
            return len(self.special) - 1
        if frm == len(self.rows):
            return min(len(self.rows[to]) - 1, sum(wdt for _l, wdt in self.special[:self.col]))
        return min(self.col, len(self.rows[to]) - 1)

    def press(self, r: int, c: int) -> None:
        if r < len(self.rows):
            ch = self.rows[r][c]
            self.type(ch.upper() if self.shift else ch)
            return
        key = self.special[c][0]
        if key == "⇧":
            self.shift = not self.shift
        elif key == "SPACE":
            self.type(" ")
        elif key == "⌫":
            self.text = self.text[:-1]
        elif key == "CLEAR":
            self.text = ""
        else:
            self.done()

    def type(self, ch: str) -> None:
        if len(self.text) < self.limit:
            self.text = (self.text + ch)[:self.limit]

    def done(self) -> None:
        self.w.keyboard = None
        self.on_done(self.text.strip())

    def cancel(self) -> None:
        self.w.keyboard = None
        if self.on_cancel:
            self.on_cancel()

    def paint(self, p: QPainter) -> None:
        w = self.w
        W, H = w.width(), w.height()
        nrows = len(self.rows) + 1
        ws = w._s()
        s = min(ws, (H - 202 * ws) / (290 + nrows * 96))   # the whole keyboard fits between the bars at any size
        p.fillRect(w.rect(), QColor(0, 0, 0, 165))
        unit = min(96 * s, (W - 160 * s) / 10.6)
        gap = unit * 0.12
        kw = unit - gap
        pw = 10 * unit + 80 * s
        ph = nrows * unit + 290 * s                          # (40 of it: the controller's shortcuts)
        panel = QRectF((W - pw) / 2, max(100 * ws, H - 76 * ws - ph - 20 * s), pw, ph)
        w._hit.append((panel, "kb_panel", 0))
        path = QPainterPath()
        path.addRoundedRect(panel, 26 * s, 26 * s)
        p.fillPath(path, QColor(theme.CURRENT.bg2))
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 40), 1.5 * s))
        p.drawPath(path)
        x0 = panel.left() + 40 * s
        y = panel.top() + 30 * s
        cd = 36 * s
        cr = QRectF(panel.right() - 40 * s - cd, y, cd, cd)
        hot_close = getattr(w, "_hovered", None) == ("kb_close", 0)
        p.setPen(QPen(QColor(255, 255, 255, 220 if hot_close else 80), 1.5 * s))
        p.setBrush(QColor(theme.CURRENT.danger) if hot_close else QColor(255, 255, 255, 24))
        p.drawEllipse(cr)
        p.setBrush(Qt.NoBrush)
        xpen = QPen(QColor("white"), 2.4 * s, Qt.SolidLine, Qt.RoundCap)
        p.setPen(xpen)
        xk = cd * 0.24
        cc = cr.center()
        p.drawLine(QPointF(cc.x() - xk, cc.y() - xk), QPointF(cc.x() + xk, cc.y() + xk))
        p.drawLine(QPointF(cc.x() + xk, cc.y() - xk), QPointF(cc.x() - xk, cc.y() + xk))
        w._hit.append((cr.adjusted(-6 * s, -6 * s, 6 * s, 6 * s), "kb_close", 0))
        p.setFont(w._font(24 * s, 800))
        p.setPen(QColor("white"))
        p.drawText(QRectF(x0, y, pw - 80 * s - cd - 16 * s, 36 * s), Qt.AlignLeft | Qt.AlignVCenter, self.title)
        y += 48 * s
        field = QRectF(x0, y, pw - 80 * s, 64 * s)
        fp = QPainterPath()
        fp.addRoundedRect(field, 14 * s, 14 * s)
        p.fillPath(fp, QColor(0, 0, 0, 120))
        p.setPen(QPen(QColor(theme.CURRENT.accent), 2 * s))
        p.drawPath(fp)
        p.setFont(w._font(28 * s, 600))
        fm = QFontMetrics(p.font())
        shown = fm.elidedText(self.text, Qt.ElideLeft, int(field.width() - 60 * s))
        if self.text:
            p.setPen(QColor("white"))
            p.drawText(field.adjusted(22 * s, 0, -22 * s, 0), Qt.AlignLeft | Qt.AlignVCenter, shown)
        else:
            couch = w if hasattr(w, "pad_family") else getattr(w, "couch", None)
            if couch is not None and not getattr(couch, "pad_family", ""):
                p.setFont(w._font(20 * s, 500))
                p.setPen(QColor(255, 255, 255, 95))
                p.drawText(field.adjusted(30 * s, 0, -22 * s, 0), Qt.AlignLeft | Qt.AlignVCenter,
                           "Type on your keyboard or click keys…")
        if int(time.monotonic() * 2) % 2 == 0:                    # caret
            cx = field.left() + 22 * s + (fm.horizontalAdvance(shown) + 3 * s if self.text else 0)
            p.fillRect(QRectF(cx, field.top() + 16 * s, 3 * s, field.height() - 32 * s), QColor(theme.CURRENT.accent))
        w.frames.schedule(250)
        y += 64 * s + 26 * s
        p.setFont(w._font(kw * 0.36, 700))
        symbols = self.rows is not KEY_ROWS
        for r, keys in enumerate(self.rows):
            for c, ch in enumerate(keys):
                kr = QRectF(x0 + c * unit, y + r * unit, kw, kw)
                label = ch.upper() if (self.shift or not symbols) else ch
                self._key(p, kr, label, r == self.row and c == self.col, r * 100 + c)
        r = len(self.rows)
        x = x0
        for c, (lbl, wdt) in enumerate(self.special):
            kr = QRectF(x, y + r * unit, wdt * unit - gap, kw)
            text = self.done_label.upper() if lbl == "DONE" else lbl
            self._key(p, kr, text, r == self.row and c == self.col, r * 100 + c, primary=lbl == "DONE",
                      lit=lbl == "⇧" and self.shift)
            x += wdt * unit
        self._paint_shortcuts(p, x0, y + nrows * unit + 42 * s, pw - 80 * s)

    def _paint_shortcuts(self, p: QPainter, x: float, y: float, width: float) -> None:
        """Along the bottom: the controller's buttons for Backspace, Space and Enter, drawn the way the controller in
        use shows them (○ △ Options on a PlayStation pad, B X Menu on an Xbox one, a Steam controller's own) — or the
        keyboard's own Enter / Esc / Ctrl+V when driven by keyboard and mouse."""
        couch = self.w if hasattr(self.w, "pad_family") else getattr(self.w, "couch", None)
        if couch is None or not hasattr(couch.prompts, "glyph"):
            return
        if not getattr(couch, "pad_family", ""):
            hints = [("a", self.done_label), ("b", "Cancel"), ("Ctrl+V", "Paste")]
        else:
            hints = [*self.SHORTCUTS, ("start", "Enter" if self.done_label.lower() in ("search", "enter") else
                                       f"Enter ({self.done_label})")]
            hints = couch.prompts.usable_hints(hints)
        p.save()
        p.setClipRect(QRectF(x, y - 30 * couch._s(), width, 60 * couch._s()))
        for action, text in hints:
            x = couch.prompts.glyph(p, x, y, action, text)
        p.restore()

    def _key(self, p: QPainter, r: QRectF, text: str, focused: bool, idx: int, primary: bool = False,
             lit: bool = False) -> None:
        s = r.height() / 84
        path = QPainterPath()
        path.addRoundedRect(r, 12 * s, 12 * s)
        if focused:
            p.fillPath(path, QColor(255, 255, 255, 240) if not primary else QColor(theme.CURRENT.success))
            p.setPen(QColor(11, 13, 19) if not primary else QColor("white"))
        else:
            p.fillPath(path, QColor(22, 163, 74, 150) if primary else
                       QColor(theme.CURRENT.accent) if lit else QColor(255, 255, 255, 26))
            p.setPen(QColor("white"))
        f = self.w._font(min(r.height() * 0.36, 30 * s), 800)
        p.setFont(f)
        p.drawText(r, Qt.AlignCenter, text)
        self.w._hit.append((r, "key", idx))

    def hit(self, idx: int, click: bool) -> None:
        self.row, self.col = divmod(idx, 100)
        if click:
            self.press(self.row, self.col)
