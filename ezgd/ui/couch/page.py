"""What every full-screen page of couch mode is made from: rows, lists, buttons."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPainterPath

from ezgd.ui import theme


@dataclass
class Item:
    """One focusable row of a list page."""
    label: str
    action: Callable[[], None] | None = None
    note: str = ""
    kind: str = "row"              # row | primary | danger | toggle | choice | info | header | topic
    value: str = ""                # right-hand text (toggle state, chosen value)
    left: Callable[[], None] | None = None
    right: Callable[[], None] | None = None

    @property
    def focusable(self) -> bool:
        return self.kind not in ("info", "header")


class Page:
    """Base class: a full-screen page inside couch mode."""

    def __init__(self, w):
        self.w = w

    @property
    def s(self) -> float:
        return self.w._s()

    def activate(self) -> None:
        pass

    def paint(self, p: QPainter) -> None:
        pass

    def command(self, name: str) -> str | None:
        return "back" if name == "b" else None

    def hit(self, idx: int, click: bool) -> None:
        pass

    def background(self) -> str | None:
        return None

    def hints(self) -> list[tuple[str, str]]:
        return [("a", "Select"), ("b", "Back")]

    def type_text(self, text: str) -> bool:
        """A key typed on a real keyboard (not an arrow/Enter/Esc). True when the page used it."""
        return False

    # ---------------------------------------------------------- helpers
    def _smooth(self, attr: str, target: float) -> float:
        """A scroll position gliding to ``target`` (see CouchWindow.ease: by the clock, on every frame)."""
        cur = self.w.frames.ease((id(self), attr), getattr(self, attr, 0.0), target)
        setattr(self, attr, cur)
        return cur

    def _heading(self, p: QPainter, text: str, sub: str = "", y: float | None = None) -> float:
        s, W = self.s, self.w.width()
        y = 96 * s + 8 * s if y is None else y
        left = 72 * s
        p.setFont(self.w._font(34 * s, 900))
        p.setPen(QColor("white"))
        p.drawText(QRectF(left, y, W, 50 * s), Qt.AlignLeft | Qt.AlignVCenter, text)
        if sub:
            tw = QFontMetrics(p.font()).horizontalAdvance(text)
            p.setFont(self.w._font(18 * s, 600))
            p.setPen(QColor(255, 255, 255, 160))
            p.drawText(QRectF(left + tw + 28 * s, y, W - left - tw - 100 * s, 50 * s), Qt.AlignLeft | Qt.AlignVCenter,
                       QFontMetrics(p.font()).elidedText(sub, Qt.ElideRight, int(W - left - tw - 100 * s)))
        return y + 60 * s

    def _list(self, p: QPainter, items: list[Item], focus: int, rect: QRectF, scroll_attr: str,
              focused: bool = True, row_h: float | None = None, hit: int = 0) -> None:
        """A vertical list of rows (with notes, toggles and values) that scrolls to keep the focus in view.
        ``hit``: added to a row's number in the page's hit(), for a page with two lists."""
        s = self.s
        heights = []
        for it in items:
            if it.kind == "header":
                heights.append(58 * s)
            else:
                heights.append(row_h or ((86 if it.note else 62) * s))
        tops, y = [], 0.0
        for h in heights:
            tops.append(y)
            y += h + 10 * s
        total = y
        target = getattr(self, scroll_attr + "_t", 0.0)
        if 0 <= focus < len(items):
            ft, fb = tops[focus], tops[focus] + heights[focus]
            if ft - target < 0:
                target = ft - (70 * s if focus > 0 and items[focus - 1].kind == "header" else 0)
            elif fb - target > rect.height():
                target = fb - rect.height()
        target = max(0.0, min(target, max(0.0, total - rect.height())))
        setattr(self, scroll_attr + "_t", target)
        off = self._smooth(scroll_attr, target)
        p.save()
        p.setClipRect(rect.adjusted(-30 * s, -14 * s, 30 * s, 14 * s), Qt.IntersectClip)
        for k, it in enumerate(items):
            y = rect.top() + tops[k] - off
            h = heights[k]
            if y + h < rect.top() - 20 * s or y > rect.bottom() + 20 * s:
                continue
            r = QRectF(rect.left(), y, rect.width(), h)
            if it.kind == "header":
                p.setFont(self.w._font(17 * s, 800))
                p.setPen(QColor(theme.CURRENT.accent).lighter(135))
                p.drawText(r.adjusted(4 * s, 0, 0, -8 * s), Qt.AlignLeft | Qt.AlignBottom, it.label.upper())
                continue
            self._cached_row(p, it, r, focused and k == focus)
            if it.focusable:
                self.w._hit.append((r, "page", hit + k))
        p.restore()
        if total > rect.height() + 1:                       # scroll bar
            frac = rect.height() / total
            bh = max(40 * s, rect.height() * frac)
            by = rect.top() + (rect.height() - bh) * (off / max(1.0, total - rect.height()))
            bar = QPainterPath()
            bar.addRoundedRect(QRectF(rect.right() + 18 * s, by, 6 * s, bh), 3 * s, 3 * s)
            p.fillPath(bar, QColor(255, 255, 255, 70))

    def _cached_row(self, p: QPainter, it: Item, r: QRectF, focused: bool) -> None:
        """A row drawn once into a layer (with room for the focus glow) and copied while the list moves."""
        m = 10 * self.s
        c = theme.CURRENT
        key = ("row", it.label, it.note, it.kind, it.value, focused, round(r.width(), 1), round(r.height(), 1),
               round(self.s, 3), c.success, c.danger)
        self.w.frames.blit(p, r.left() - m, r.top() - m, key, r.width() + 2 * m, r.height() + 2 * m,
                           lambda q: self._row(q, it, QRectF(m, m, r.width(), r.height()), focused))

    def _row(self, p: QPainter, it: Item, r: QRectF, focused: bool) -> None:
        s = self.s
        path = QPainterPath()
        path.addRoundedRect(r, 16 * s, 16 * s)
        if it.kind == "info":
            p.fillPath(path, QColor(255, 255, 255, 10))
        elif focused:
            for k in range(3, 0, -1):
                g = QColor(255, 255, 255, 30)
                gp = QPainterPath()
                rr = r.adjusted(-k * 3 * s, -k * 3 * s, k * 3 * s, k * 3 * s)
                gp.addRoundedRect(rr, 16 * s + k * 3 * s, 16 * s + k * 3 * s)
                p.fillPath(gp, g)
            fill = {"primary": QColor(theme.CURRENT.success), "danger": QColor(theme.CURRENT.danger)}.get(
                it.kind, QColor(255, 255, 255, 235))
            p.fillPath(path, fill)
        elif it.kind == "topic":                             # (what is picked; the others are only words)
            if it.value:
                p.fillPath(path, QColor(255, 255, 255, 38))
        else:
            fill = {"primary": QColor(22, 163, 74, 70), "danger": QColor(220, 38, 38, 55)}.get(
                it.kind, QColor(255, 255, 255, 22))
            p.fillPath(path, fill)
        light = focused and it.kind not in ("primary", "danger", "info")
        fg = QColor(11, 13, 19) if light else QColor("white")
        if it.kind == "topic" and not focused and not it.value:
            fg = QColor(255, 255, 255, 165)
        sub = QColor(11, 13, 19, 170) if light else QColor(255, 255, 255, 165)
        pad = 26 * s
        right_w = 0.0
        if it.kind == "toggle":
            on = it.value == "on"
            tw, th = 70 * s, 36 * s
            tr = QRectF(r.right() - pad - tw, r.center().y() - th / 2, tw, th)
            tp = QPainterPath()
            tp.addRoundedRect(tr, th / 2, th / 2)
            p.fillPath(tp, QColor(theme.CURRENT.success) if on else QColor(120, 125, 140, 160))
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("white"))
            d = th - 8 * s
            p.drawEllipse(QRectF(tr.right() - d - 4 * s if on else tr.left() + 4 * s, tr.top() + 4 * s, d, d))
            p.setBrush(Qt.NoBrush)
            right_w = tw + 20 * s
        elif it.value and it.kind != "topic":
            p.setFont(self.w._font(19 * s, 700))
            text = (f"◂  {it.value}  ▸" if it.kind == "choice" else it.value)
            vw = min(r.width() * 0.45, QFontMetrics(p.font()).horizontalAdvance(text) + 8 * s)
            p.setPen(fg)
            p.drawText(QRectF(r.right() - pad - vw, r.top(), vw, r.height()), Qt.AlignRight | Qt.AlignVCenter,
                       QFontMetrics(p.font()).elidedText(text, Qt.ElideLeft, int(vw)))
            right_w = vw + 20 * s
        inner = r.adjusted(pad, 0, -pad - right_w, 0)
        if it.note:
            p.setFont(self.w._font(21 * s, 700))
            p.setPen(fg)
            p.drawText(QRectF(inner.left(), r.top() + 12 * s, inner.width(), 32 * s), Qt.AlignLeft | Qt.AlignVCenter,
                       QFontMetrics(p.font()).elidedText(it.label, Qt.ElideRight, int(inner.width())))
            p.setFont(self.w._font(16 * s, 500))
            p.setPen(sub)
            p.drawText(QRectF(inner.left(), r.top() + 44 * s, inner.width(), 28 * s), Qt.AlignLeft | Qt.AlignVCenter,
                       QFontMetrics(p.font()).elidedText(it.note, Qt.ElideRight, int(inner.width())))
        else:
            p.setFont(self.w._font(21 * s, 700))
            p.setPen(fg)
            p.drawText(inner, Qt.AlignLeft | Qt.AlignVCenter,
                       QFontMetrics(p.font()).elidedText(it.label, Qt.ElideRight, int(inner.width())))

    @staticmethod
    def _step(items: list[Item], i: int, d: int) -> int:
        """The next focusable row from ``i`` in direction ``d`` (or ``i`` when there is none)."""
        j = i + d
        while 0 <= j < len(items):
            if items[j].focusable:
                return j
            j += d
        return i

    @staticmethod
    def _first(items: list[Item]) -> int:
        return next((k for k, it in enumerate(items) if it.focusable), 0)

    def _list_command(self, items: list[Item], attr: str, name: str) -> str | None:
        i = getattr(self, attr)
        if name in ("lt", "rt"):                         # triggers: a page at a time
            j = i
            for _ in range(5):
                j = self._step(items, j, 1 if name == "rt" else -1)
            setattr(self, attr, j)
        elif name == "up":
            j = self._step(items, i, -1)
            if j == i:
                return "top"
            setattr(self, attr, j)
        elif name == "down":
            setattr(self, attr, self._step(items, i, 1))
        elif name in ("left", "right") and 0 <= i < len(items):
            fn = items[i].left if name == "left" else items[i].right
            if fn:
                fn()
        elif name == "a" and 0 <= i < len(items):
            if items[i].action:
                items[i].action()
        elif name == "b":
            return "back"
        return None
