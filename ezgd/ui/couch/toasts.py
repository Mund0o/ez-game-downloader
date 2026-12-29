"""Messages inside couch mode."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from PySide6.QtCore import QRectF, QTimer, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPainterPath, QPen

from ezgd.ui import theme
from ezgd.ui.couch.part import CouchPart
from ezgd.ui.widgets.common import ToastHost

if TYPE_CHECKING:
    from ezgd.ui.couch.window import CouchWindow

log = logging.getLogger(__name__)


class CouchToasts:
    """Messages inside couch mode: big, painted in the bottom-right corner (desktop pop-ups would be tiny on a TV,
    or hidden behind the full-screen window)."""

    LIMIT = 3

    def __init__(self, owner: "CouchWindow"):
        self.owner = owner
        self.reduce_motion = False
        self.items: list[dict] = []
        self._recent: dict[str, float] = {}
        self._timer = QTimer(owner)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._tick)

    def show(self, title: str, text: str = "", kind: str = "info", action: tuple | None = None) -> None:
        key = f"{title}|{text}"
        now = time.monotonic()
        if now - self._recent.get(key, 0) < 3:          # collapse duplicates
            return
        self._recent[key] = now
        ToastHost.history.append({"time": time.time(), "title": title, "text": text, "kind": kind})
        del ToastHost.history[:-200]
        if ToastHost.history_changed:
            try:
                ToastHost.history_changed()
            except Exception:
                log.exception("notification history update failed")
        life = (10.0 if kind == "error" else 6.0) + min(14.0, 0.04 * len(text))
        self.items.append({"title": title, "text": text, "kind": kind, "action": action, "until": now + life,
                           "born": now})
        del self.items[:-self.LIMIT]
        if not self._timer.isActive():
            self._timer.start()
        self.owner.update()

    def relayout(self) -> None:
        self.owner.update()

    def dismiss(self, idx: int) -> None:
        if 0 <= idx < len(self.items):
            self.items.pop(idx)
            self.owner.update()

    def _tick(self) -> None:
        now = time.monotonic()
        before = len(self.items)
        self.items = [t for t in self.items if t["until"] > now]
        if len(self.items) != before:
            self.owner.update()
        if not self.items:
            self._timer.stop()

    def stop(self) -> None:
        self._timer.stop()


class ToastView(CouchPart):
    def paint(self, p: QPainter) -> None:
        items = self.w.toasts.items
        if not items:
            return
        s, W, H = self.w._s(), self.w.width(), self.w.height()
        bar = 76 * s
        s = min(s, H / 800)                              # messages stay a sensible size on a big interface
        tw = min(620 * s, W * 0.45)
        y = H - bar - 22 * s
        now = time.monotonic()
        for k in range(len(items) - 1, -1, -1):
            t = items[k]
            f_title, f_text = self.w._font(20 * s, 800), self.w._font(17 * s, 500)
            inner = tw - 76 * s
            p.setFont(f_text)
            th = p.boundingRect(QRectF(0, 0, inner, 1000), Qt.TextWordWrap, t["text"]).height() if t["text"] else 0
            th = min(th, 5 * QFontMetrics(f_text).lineSpacing())
            h = 30 * s + 28 * s + (th + 6 * s if th else 0) + (30 * s if t.get("action") else 0) + 14 * s
            y -= h
            r = QRectF(W - tw - 36 * s, y, tw, h)
            fade = 1.0 if self.w.toasts.reduce_motion else min(1.0, (now - t["born"]) / 0.18,
                                                               max(0.0, (t["until"] - now) / 0.4))
            p.setOpacity(max(0.0, fade))
            path = QPainterPath()
            path.addRoundedRect(r, 18 * s, 18 * s)
            p.fillPath(path, QColor(18, 20, 28, 240))
            color = {"error": theme.CURRENT.danger, "warning": theme.CURRENT.warning,
                     "success": theme.CURRENT.success}.get(t["kind"], theme.CURRENT.accent)
            p.fillRect(QRectF(r.left(), r.top() + 16 * s, 6 * s, r.height() - 32 * s), QColor(color))
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(255, 255, 255, 30), 1.5 * s))
            p.drawPath(path)
            p.setFont(f_title)
            p.setPen(QColor("white"))
            p.drawText(QRectF(r.left() + 36 * s, r.top() + 18 * s, inner, 30 * s), Qt.AlignLeft | Qt.AlignVCenter,
                       QFontMetrics(f_title).elidedText(t["title"], Qt.ElideRight, int(inner)))
            if th:
                p.setFont(f_text)
                p.setPen(QColor(255, 255, 255, 190))
                p.drawText(QRectF(r.left() + 36 * s, r.top() + 54 * s, inner, th), Qt.TextWordWrap, t["text"])
            if t.get("action"):
                p.setFont(self.w._font(16 * s, 800))
                p.setPen(QColor(theme.CURRENT.accent).lighter(140))
                p.drawText(QRectF(r.left() + 36 * s, r.bottom() - 40 * s, inner, 26 * s),
                           Qt.AlignLeft | Qt.AlignVCenter, t["action"][0] + "  ›")
            p.setOpacity(1.0)
            self.w._hit.append((r, "toast", k))
            y -= 12 * s
            if fade < 1.0:
                self.w.frames.schedule(30)
