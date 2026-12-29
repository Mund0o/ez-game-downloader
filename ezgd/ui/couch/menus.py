"""Boxes and menus over the page: questions, progress, choices, error reports."""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QFontMetrics, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QApplication

from ezgd.ui import theme
from ezgd.ui.couch.overlay import Overlay
from ezgd.ui.couch.part import CouchPart
from ezgd.ui.couch.words import X_INDEX


class Menus(CouchPart):
    def show(self, title: str, text: str = "", buttons=None, lines=None, focus: int = 0,
             cancel=None, tag: str = "") -> None:
        self.w.pads.cancel_repeat()
        self.w.keyboard = None
        self.w.overlay = Overlay(title, text, list(buttons or [("OK", self.close, "primary")]), focus,
                                 list(lines or []), cancel=cancel or self.close, tag=tag)
        self.w.update()

    def show_crash(self, report) -> None:
        """An error report inside couch mode (with its code to copy) — a desktop window would be hidden under it."""
        def copy(what: str, text: str) -> None:
            QApplication.clipboard().setText(text)
            self.w.toasts.show("Copied", f"The {what} is on the clipboard.", "success")
        where = f"Saved as {report.path.name} in the app's log folder." if getattr(report, "path", None) else ""
        self.show("Something went wrong", f"{report.summary}\n\nError code: {report.code}. {where} Couch "
                  "mode keeps working.",
                  [("Copy the error code", lambda: copy("error code", report.code), "primary"),
                   ("Copy the full report", lambda: copy("full report", report.text), "ghost"),
                   ("Close", self.close, "ghost")], tag="crash")

    def busy(self, title: str, text: str = "") -> None:
        self.w.overlay = Overlay(title, text, busy=True, tag="busy")
        self.w.update()

    def message(self, title: str, text: str = "") -> None:
        self.show(title, text, [("OK", self.close, "primary")])

    def menu(self, title: str, rows: list[tuple], text: str = "", lines=None, focus: int = 0) -> None:
        """A vertical list of choices: rows are (label, action, kind[, note])."""
        self.w.keyboard = None
        buttons = [(r[0], r[1], r[2]) for r in rows]
        notes = [(r[3] if len(r) > 3 else "") or "" for r in rows]
        self.w.overlay = Overlay(title, text, buttons, focus, list(lines or []), cancel=self.close,
                                 menu=True, notes=notes, tag="menu")
        self.w.update()

    def close(self) -> None:
        self.w.overlay = None
        self.w.update()

    def command(self, name: str) -> None:
        o = self.w.overlay
        if o is None:
            return
        if o.busy:
            if name == "b" and o.cancel is not None and o.tag == "starting":
                o.cancel()
            elif o.cancel is not None and o.tag.startswith("fixing:") and o.buttons:
                if name == "b":
                    o.cancel()
                elif name == "a":
                    o.buttons[o.focus][1]()
                elif name in ("left", "right"):
                    o.focus = 0 if name == "left" else len(o.buttons) - 1
            return
        n = len(o.buttons)
        if o.menu:
            if name in ("lt", "rt"):
                o.focus = max(0, min(n - 1, o.focus + (5 if name == "rt" else -5)))
            elif name == "up":
                o.focus = max(0, o.focus - 1)
            elif name == "down":
                o.focus = min(n - 1, o.focus + 1)
            elif name == "a" and n:
                o.buttons[o.focus][1]()
            elif name == "b":
                (o.cancel or self.close)()
            return
        if name in ("left", "up"):
            o.focus = max(0, o.focus - 1)
        elif name in ("right", "down"):
            o.focus = min(n - 1, o.focus + 1)
        elif name == "a" and n:
            o.buttons[o.focus][1]()
        elif name == "b":
            (o.cancel or self.close)()

    def _paint_launch(self, p: QPainter, o: Overlay) -> None:
        """Play was pressed: the whole screen is the game's — its art, its name, a quiet spinner. Steam's windows
        stay behind this until the game itself is up."""
        s, W, H = self.w._s(), self.w.width(), self.w.height()
        e = getattr(self.w.playing, "_launch_entry", None)
        layer = self.w.images.layer(self.w.covers.hero_url(e), W, H, "home") if e is not None else None
        if layer is not None:
            p.drawImage(QPointF(0, 0), layer)
        else:
            p.fillRect(self.w.rect(), QColor(theme.CURRENT.bg0))
        shade = QLinearGradient(0, 0, 0, H)
        shade.setColorAt(0.0, QColor(0, 0, 0, 90))
        shade.setColorAt(0.55, QColor(0, 0, 0, 150))
        shade.setColorAt(1.0, QColor(0, 0, 0, 235))
        p.fillRect(self.w.rect(), QBrush(shade))
        title = e.title if e is not None else o.title
        p.setPen(QColor("white"))
        p.setFont(self.w._font(min(84 * s, W * 0.06), 900))
        tr = QRectF(W * 0.1, H * 0.56, W * 0.8, 120 * s)
        p.drawText(tr, Qt.AlignHCenter | Qt.AlignBottom | Qt.TextWordWrap, title)
        p.setFont(self.w._font(24 * s, 600))
        p.setPen(QColor(255, 255, 255, 200))
        p.drawText(QRectF(0, H * 0.56 + 132 * s, W, 40 * s), Qt.AlignCenter,
                   "Starting…" if o.text != "Have fun!" else "Have fun!")
        t = time.monotonic()
        for k in range(3):
            a = 0.3 + 0.7 * max(0.0, math.sin(t * 4.5 - k * 0.8))
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, int(255 * a)))
            p.drawEllipse(QPointF(W / 2 - 40 * s + k * 40 * s, H * 0.56 + 200 * s), 10 * s, 10 * s)
        p.setBrush(Qt.NoBrush)
        self.w.frames.schedule(16)

    def _paint_super_preview(self, p, o):
        from ezgd.ui.icons import icon
        from ezgd.ui.widgets.super_deep import BRAIN_INFO, INTRO, STEPS, paint_banner

        # Draw the whole preview at one scale so even large UI settings leave Back visible.
        s = min(self.w._s() * 1.16, self.w.width() / 1170, self.w.height() / 870)
        left, top = (self.w.width() - 1080 * s) / 2, (self.w.height() - 780 * s) / 2
        p.save()
        p.translate(left, top)
        p.scale(s, s)
        p.setPen(QPen(QColor(theme.CURRENT.border), 2))
        p.setBrush(QColor(theme.CURRENT.bg1))
        p.drawRoundedRect(QRectF(0, 0, 1080, 780), 28, 28)
        paint_banner(p, QRectF(18, 18, 1044, 226), True, 0 if self.w.reduce_motion else self.w.frames.frame_now)
        if not self.w.reduce_motion:
            self.w.frames.schedule(33)

        def text(x, y, width, height, value, px, weight=500, color="#c4cee2"):
            p.setFont(self.w._font(px, weight))
            p.setPen(QColor(color))
            p.drawText(QRectF(x, y, width, height), Qt.AlignVCenter | Qt.TextWordWrap, value)

        text(56, 43, 540, 34, o.text, 22, 700, "#ccb5ff")
        text(56, 76, 540, 72, o.title, 54, 900, "white")
        text(56, 146, 540, 68, INTRO, 24)
        for i, (symbol, color, _, _) in enumerate(STEPS):
            title, body = o.lines[i]
            y = 258 + i * 96
            icon(symbol, color, 38).paint(p, QRect(50, y + 29, 38, 38))
            text(106, y, 206, 96, title, 25, 700, color)
            text(325, y, 710, 96, body, 23)
            p.setPen(QPen(QColor(theme.CURRENT.border), 1))
            p.drawLine(52, y + 96, 1028, y + 96)
        name, size = o.lines[-1]
        icon("brain", "#ccb5ff", 38).paint(p, QRect(50, 579, 38, 38))
        text(106, 568, 206, 60, name, 25, 700, "#ccb5ff")
        text(325, 555, 710, 86, BRAIN_INFO, 23)
        text(52, 655, 690, 35, size + "  ·  One-time setup for Super Deep.", 22, 600)
        text(52, 691, 690, 38, "Runs locally between tests. Turn it off at any time.", 22)
        p.restore()
        back = QRectF(left + 814 * s, top + 660 * s, 210 * s, 70 * s)
        self.w.tiles._pill(p, back, o.buttons[0][0], "primary", True)
        self.w._hit.append((back, "overlay", 0))
        self.w._hit.append((self.w.top_bar.x_rect(), "x", X_INDEX))

    def paint(self, p: QPainter) -> None:
        o = self.w.overlay
        if o.tag == "starting":
            self._paint_launch(p, o)
            return
        s, W, H = self.w._s(), self.w.width(), self.w.height()
        p.fillRect(self.w.rect(), QColor(0, 0, 0, 170))
        if o.tag == "super-deep":
            self._paint_super_preview(p, o)
            return
        cw = min(W - 80 * s, (1080 if o.menu else 980) * s)
        f_title = self.w._font(36 * s, 900)
        f_text = self.w._font(21 * s, 500)
        f_line = self.w._font(19 * s, 500)
        inner = cw - 96 * s
        h = 56 * s
        p.setFont(f_title)
        th = p.boundingRect(QRectF(0, 0, inner, 1000), Qt.TextWordWrap, o.title).height()
        h += th + 16 * s
        xh = 0.0
        if o.text:
            p.setFont(f_text)
            xh = p.boundingRect(QRectF(0, 0, inner, 1000), Qt.TextWordWrap, o.text).height()
            h += xh + 18 * s
        lh = []
        p.setFont(f_line)
        for k, v in o.lines:
            vh = p.boundingRect(QRectF(0, 0, inner - 220 * s, 1000), Qt.TextWordWrap, v).height()
            lh.append(max(30 * s, min(vh, 90 * s) + 8 * s))
        h += sum(lh) + (12 * s if lh else 0)
        row_h = [((76 if (o.notes[k] if k < len(o.notes) else "") else 58) * s) for k in range(len(o.buttons))] \
            if o.menu else []
        if o.menu:
            list_h = sum(row_h) + 10 * s * max(0, len(row_h) - 1)
            room = H - 80 * s - h - 40 * s
            h += min(list_h, max(room, 2 * 76 * s)) + 40 * s
        else:
            h += (88 * s if o.buttons else 60 * s) + 24 * s
        h = min(h, H - 80 * s)
        r = QRectF((W - cw) / 2, (H - h) / 2, cw, h)
        path = QPainterPath()
        path.addRoundedRect(r, 24 * s, 24 * s)
        p.fillPath(path, QColor(theme.CURRENT.bg2))
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 40), 1.5 * s))
        p.drawPath(path)
        x, y = r.left() + 48 * s, r.top() + 44 * s
        align = Qt.TextWordWrap
        p.setFont(f_title)
        p.setPen(QColor("white"))
        p.drawText(QRectF(x, y, inner, th), align, o.title)
        y += th + 16 * s
        if o.text:
            p.setFont(f_text)
            p.setPen(QColor(255, 255, 255, 205))
            p.drawText(QRectF(x, y, inner, xh), align, o.text)
            y += xh + 18 * s
        p.setFont(f_line)
        for (k, v), hh in zip(o.lines, lh):
            p.setPen(QColor(255, 255, 255, 140))
            p.drawText(QRectF(x, y, 210 * s, hh), Qt.AlignLeft | Qt.AlignTop, k)
            p.setPen(QColor(255, 255, 255, 230))
            p.drawText(QRectF(x + 220 * s, y, inner - 220 * s, hh), Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap, v)
            y += hh
        if o.busy and o.progress is not None:
            # a progress bar (how far "Fix my game" is), moving smoothly to the latest value
            o.shown_progress += (o.progress - o.shown_progress) * (1.0 if self.w.reduce_motion else 0.18)
            if abs(o.progress - o.shown_progress) > 0.002:
                self.w.frames.schedule(30)
            bar = QRectF(x, r.bottom() - 70 * s, inner, 18 * s)
            track = QPainterPath()
            track.addRoundedRect(bar, 9 * s, 9 * s)
            p.fillPath(track, QColor(255, 255, 255, 40))
            done = QRectF(bar.left(), bar.top(), max(bar.height(), bar.width() * min(1.0, o.shown_progress)),
                          bar.height())
            fill = QPainterPath()
            fill.addRoundedRect(done, 9 * s, 9 * s)
            p.fillPath(fill, QColor(theme.CURRENT.accent))
            p.setFont(self.w._font(17 * s, 700))
            p.setPen(QColor(255, 255, 255, 200))
            p.drawText(QRectF(x, r.bottom() - 46 * s, inner, 30 * s), Qt.AlignRight | Qt.AlignVCenter,
                       f"{int(round(min(1.0, o.shown_progress) * 100))} %")
            left = x
            for index, (text, _, style) in enumerate(o.buttons):
                p.setFont(self.w._font(44 * s * 0.4, 800))
                width = QFontMetrics(p.font()).horizontalAdvance(text) + 56 * s
                br = QRectF(left, r.bottom() - 48 * s, width, 36 * s)
                self.w.tiles._pill(p, br, text, style, o.focus == index)
                self.w._hit.append((br, "overlay", index))
                left += width + 10 * s
            return
        if o.busy:
            # a simple spinner: three dots that pulse
            t = time.monotonic()
            for k in range(3):
                a = 0.35 + 0.65 * max(0.0, math.sin(t * 5 - k * 0.7))
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, int(255 * a)))
                p.drawEllipse(QPointF(x + 14 * s + k * 34 * s, r.bottom() - 52 * s), 9 * s, 9 * s)
            p.setBrush(Qt.NoBrush)
            self.w.frames.schedule(60)
            return
        if o.menu:
            self._paint_menu(p, o, QRectF(x, y + 6 * s, inner, r.bottom() - 30 * s - y - 6 * s), row_h)
            self.w._hit.append((self.w.top_bar.x_rect(), "x", X_INDEX))
            return
        bx = x
        by = r.bottom() - 40 * s - 64 * s
        for k, (text, _fn, kind) in enumerate(o.buttons):
            p.setFont(self.w._font(64 * s * 0.36, 800))
            bw = max(200 * s, QFontMetrics(p.font()).horizontalAdvance(text) + 80 * s)
            bw = min(bw, r.right() - 48 * s - bx)
            br = QRectF(bx, by, bw, 64 * s)
            self.w.tiles._pill(p, br, text, kind, k == o.focus)
            self.w._hit.append((br, "overlay", k))
            bx += bw + 20 * s
        self.w._hit.append((self.w.top_bar.x_rect(), "x", X_INDEX))

    def _paint_menu(self, p: QPainter, o: Overlay, rect: QRectF, row_h: list[float]) -> None:
        s = self.w._s()
        tops, y = [], 0.0
        for hh in row_h:
            tops.append(y)
            y += hh + 10 * s
        total = y - 10 * s
        if 0 <= o.focus < len(tops):
            ft, fb = tops[o.focus], tops[o.focus] + row_h[o.focus]
            if ft < o.scroll:
                o.scroll = ft
            elif fb - o.scroll > rect.height():
                o.scroll = fb - rect.height()
        o.scroll = max(0.0, min(o.scroll, max(0.0, total - rect.height())))
        p.save()
        p.setClipRect(rect.adjusted(-12 * s, -6 * s, 12 * s, 6 * s), Qt.IntersectClip)
        for k, (text, _fn, kind) in enumerate(o.buttons):
            r = QRectF(rect.left(), rect.top() + tops[k] - o.scroll, rect.width(), row_h[k])
            if r.bottom() < rect.top() - 10 * s or r.top() > rect.bottom() + 10 * s:
                continue
            focused = k == o.focus
            path = QPainterPath()
            path.addRoundedRect(r, 14 * s, 14 * s)
            base = {"play": theme.CURRENT.success, "primary": theme.CURRENT.accent, "danger": theme.CURRENT.danger,
                    "stop": theme.CURRENT.danger}.get(kind)
            if focused:
                p.fillPath(path, QColor(base) if base else QColor(255, 255, 255, 235))
                fg, sub = (QColor("white"), QColor(255, 255, 255, 200)) if base else \
                    (QColor(11, 13, 19), QColor(11, 13, 19, 170))
            else:
                c = QColor(base) if base else QColor(255, 255, 255)
                c.setAlpha(60 if base else 20)
                p.fillPath(path, c)
                fg, sub = QColor("white"), QColor(255, 255, 255, 160)
            note = o.notes[k] if k < len(o.notes) else ""
            p.setFont(self.w._font(21 * s, 700))
            p.setPen(fg)
            fm = QFontMetrics(p.font())
            if note:
                p.drawText(QRectF(r.left() + 24 * s, r.top() + 8 * s, r.width() - 48 * s, 32 * s),
                           Qt.AlignLeft | Qt.AlignVCenter, fm.elidedText(text, Qt.ElideRight, int(r.width() - 48 * s)))
                p.setFont(self.w._font(16 * s, 500))
                p.setPen(sub)
                p.drawText(QRectF(r.left() + 24 * s, r.top() + 40 * s, r.width() - 48 * s, 26 * s),
                           Qt.AlignLeft | Qt.AlignVCenter,
                           QFontMetrics(p.font()).elidedText(note, Qt.ElideRight, int(r.width() - 48 * s)))
            else:
                p.drawText(r.adjusted(24 * s, 0, -24 * s, 0), Qt.AlignLeft | Qt.AlignVCenter,
                           fm.elidedText(text, Qt.ElideRight, int(r.width() - 48 * s)))
            self.w._hit.append((r, "overlay", k))
        p.restore()
        if total > rect.height() + 1:
            frac = rect.height() / total
            bh = max(36 * s, rect.height() * frac)
            by = rect.top() + (rect.height() - bh) * (o.scroll / max(1.0, total - rect.height()))
            bar = QPainterPath()
            bar.addRoundedRect(QRectF(rect.right() + 14 * s, by, 6 * s, bh), 3 * s, 3 * s)
            p.fillPath(bar, QColor(255, 255, 255, 80))
