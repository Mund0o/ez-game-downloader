"""The Home tab: the game to go on with, and the shelf."""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPen

from ezgd.ui import theme
from ezgd.ui.couch.part import CouchPart
from ezgd.ui.couch.words import playtime, T_HOME
from ezgd.ui.widgets.common import relative_time


class HomeTab(CouchPart):
    def paint(self, p: QPainter) -> None:
        s, W, H = self.w._s(), self.w.width(), self.w.height()
        items = self.w._items(T_HOME)
        top_h, bot_h = 96 * s, 76 * s
        if not items:
            p.setPen(QColor("white"))
            p.setFont(self.w._font(40 * s, 800))
            p.drawText(QRectF(0, H * 0.32, W, 60 * s), Qt.AlignCenter, "No games yet")
            p.setFont(self.w._font(22 * s))
            p.setPen(QColor(255, 255, 255, 170))
            p.drawText(QRectF(0, H * 0.32 + 70 * s, W, 40 * s), Qt.AlignCenter,
                       "Find one in the Store tab (press A) — it shows up here, ready to play.")
            return
        e = self.w._focused_entry()
        # a big interface on a short screen (200 % at 1440p leaves 540 of the 1080 design units): everything in the
        # hero shrinks a step and the shelf gets shorter, so the hero never runs into the shelf
        room = (H - top_h - bot_h) / s                      # design units between the bars
        f = 1.0 if room >= 800 else max(0.62, 0.62 + (room - 360) / (800 - 360) * 0.38)
        tile_h = min(H * 0.30, 330 * s) if f >= 1.0 else min(H * 0.30, 330 * s, (room * 0.40) * s)
        tile_w = tile_h * 2 / 3
        gap = 28 * s
        label_gap = 56 * s * (1.0 if f >= 1.0 else 0.75)
        shelf_y = H - bot_h - 44 * s * f - tile_h
        rel = (e.release or {}) if e is not None else {}
        update = rel.get("status") == "update" and rel.get("latest")
        title_px = min(76 * s * f, W * 0.05)
        hero_h = (30 + 14 + 40 + (34 if update else 0) + 10 + 68) * s * f + title_px * 1.3
        free = shelf_y - label_gap - top_h - hero_h
        # hero text
        left = 72 * s
        y = top_h + max(40 * s, (shelf_y - top_h) * 0.18) if f >= 1.0 else top_h + max(8 * s, free * 0.4)
        if e is not None:
            p.setFont(self.w._font(15 * s * max(0.8, f), 800))
            p.setPen(QColor(theme.CURRENT.accent).lighter(130))
            if e.id in self.w.running:
                label_ = "SUSPENDED" if e.id in self.w.suspended else "PLAYING NOW"
            else:
                label_ = "CONTINUE PLAYING" if e.last_played_at else "IN YOUR LIBRARY"
            p.drawText(QRectF(left, y, W * 0.6, 24 * s * f), Qt.AlignLeft | Qt.AlignVCenter, label_)
            y += 30 * s * f
            title_font = self.w._font(title_px, 900)
            p.setFont(title_font)
            p.setPen(QColor("white"))
            lines = 2 if f >= 1.0 else 1                     # short screen: one line, cut with "…"
            tr = QRectF(left, y, W * 0.62, title_px * 1.3 * lines)
            if lines == 1:
                fm = QFontMetrics(title_font)
                p.drawText(tr, Qt.AlignLeft | Qt.AlignVCenter, fm.elidedText(e.title, Qt.ElideRight, int(tr.width())))
                y += tr.height() + 14 * s * f
            else:
                bound = p.boundingRect(tr, Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap, e.title)
                p.drawText(tr, Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap, e.title)
                y += min(bound.height(), tr.height()) + 14 * s
            meta = [self.w.state_text(e), playtime(e.playtime_seconds)]
            if e.last_played_at:
                meta.append("last played " + relative_time(e.last_played_at))
            if e.source:
                meta.append(theme.source_name(e.source))
            p.setFont(self.w._font(21 * s * f, 500))
            p.setPen(QColor(255, 255, 255, 200))
            mw = W * 0.7
            p.drawText(QRectF(left, y, mw, 30 * s * f), Qt.AlignLeft | Qt.AlignVCenter,
                       QFontMetrics(p.font()).elidedText("  ·  ".join(meta), Qt.ElideRight, int(mw)))
            y += 40 * s * f
            if update:
                p.setFont(self.w._font(17 * s * f, 700))
                p.setPen(QColor(theme.CURRENT.warning))
                p.drawText(QRectF(left, y, W * 0.7, 26 * s * f), Qt.AlignLeft | Qt.AlignVCenter,
                           f"Update available: {rel['latest']} (you have {rel.get('version')}) — Manage → Update")
                y += 34 * s * f
            y += 10 * s * f
            bx = left
            bh = 68 * s * f
            for i, (text, _fn, kind) in enumerate(self.w.playing.buttons()):
                p.setFont(self.w._font(bh * 0.36, 800))
                bw = max((260 if i == 0 else 200) * s * f, QFontMetrics(p.font()).horizontalAdvance(text) + 70 * s * f)
                r = QRectF(bx, y, bw, bh)
                self.w.tiles._pill(p, r, text, kind, self.w.zone == "buttons" and self.w.button_index == i and
                                   self.w.overlay is None)
                self.w._hit.append((r, "button", i))
                bx += bw + 22 * s
        # shelf
        p.setFont(self.w._font(17 * s * max(0.8, f), 800))
        p.setPen(QColor(255, 255, 255, 190))
        p.drawText(QRectF(left, shelf_y - label_gap, 600 * s, 28 * s * f), Qt.AlignLeft | Qt.AlignVCenter,
                   f"YOUR GAMES  ·  {len(items)}")
        i = self.w.index[T_HOME]
        # keep the focused tile in view: scroll so it sits at the left third when possible
        target = max(0.0, i * (tile_w + gap) - (W * 0.33 - left))
        maxoff = max(0.0, len(items) * (tile_w + gap) - gap - (W - 2 * left))
        self.w._scroll_target[0] = min(target, maxoff)
        off = self.w._scroll[0] = self.w.frames.ease("home", self.w._scroll[0], self.w._scroll_target[0])
        focused_draw = None
        for k, ent in enumerate(items):
            x = left + k * (tile_w + gap) - off
            if x > W or x + tile_w < 0:
                continue
            r = QRectF(x, shelf_y, tile_w, tile_h)
            if k == i and self.w.zone == "main" and self.w.overlay is None:
                focused_draw = (ent, r, k)
                continue
            self.w.tiles.tile(p, ent, r, False, k)
        if focused_draw is not None:                         # drawn last: on top of its neighbours
            self.w.tiles.tile(p, focused_draw[0], focused_draw[1], True, focused_draw[2])
        elif 0 <= i < len(items):
            x = left + i * (tile_w + gap) - off
            r = QRectF(x, shelf_y, tile_w, tile_h)
            p.setPen(QPen(QColor(255, 255, 255, 110), 2 * s))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(r.adjusted(-4 * s, -4 * s, 4 * s, 4 * s), 14 * s, 14 * s)
