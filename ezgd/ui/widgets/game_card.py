"""A game's card — picture, name, where it is from, how big it is. Drawn once and kept, the same in every list: Home,
All Games and the Wishlist."""

from __future__ import annotations

import re
from collections import OrderedDict

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QPixmap

from ezgd.catalog.models import GameGroup
from ezgd.core.fsutil import format_bytes
from ezgd.ui import ratings, theme
from ezgd.ui.icons import icon
from ezgd.ui.widgets.picture import draw_initials, fitted, outline

RADIUS = 12
BODY = 62                               # the text under the picture, px


def cover_url(group: GameGroup) -> str | None:
    return group.primary.cover_url or next((e.cover_url for e in group.entries if e.cover_url), None)


_SIZE = re.compile(r"\d+(?:[.,]\d+)?(?:\s*[-–/]\s*\d+(?:[.,]\d+)?)?\s*[KMGT]i?B", re.I)


def size_text(group: GameGroup) -> str:
    g = next((e for e in group.entries if e.size_text or e.size_bytes), None)
    if g is None:
        return ""
    text = (g.size_text or format_bytes(g.size_bytes)).strip()
    m = _SIZE.search(text)                  # ("from 117.9 GB [Selective Download]": only the size has room on a card)
    return m.group(0) if m else text if len(text) <= 10 else ""


def where_text(group: GameGroup) -> tuple[str, str]:
    """("FitGirl +1", " · Arcade")"""
    site = theme.source_name(group.sources[0]) + (f" +{len(group.sources) - 1}" if len(group.sources) > 1 else "")
    return site, f" · {group.genres[0]}" if group.genres else ""


def tooltip(g: GameGroup) -> str:
    lines = [g.title, "Available from: " + ", ".join(theme.source_name(s) for s in g.sources)]
    for s in g.sources:
        pw = theme.source_password(s)
        if pw:
            lines.append(f"🔒 {theme.source_name(s)} archives are password-protected (password: {pw})")
    return "\n".join(lines)


def heart_rect(r: QRectF) -> QRectF:
    """Where a card's heart is, on its picture."""
    return QRectF(r.right() - 40, r.top() + 8, 32, 32)


def draw_heart(p: QPainter, r: QRectF, on: bool, hover: bool) -> None:
    pal = theme.CURRENT
    p.save()
    p.setPen(QPen(QColor(pal.accent if hover else pal.border), 1))
    p.setBrush(QColor(pal.bg1))
    p.drawEllipse(r)
    pm = icon("heart-filled" if on else "heart", pal.danger if on else pal.text, 18).pixmap(36, 36)
    p.drawPixmap(QRectF(r.center().x() - 8.5, r.center().y() - 8.5, 17, 17), pm, QRectF(pm.rect()))
    p.restore()


class CardPainter:
    _cards: "OrderedDict[tuple, QPixmap]" = OrderedDict()              # finished cards of every list, reused
    KEPT = 220

    def __init__(self, covers):
        self.covers = covers
        self.ratings = ratings.store(covers.bridge)

    def card(self, group: GameGroup, w: int, dpr: float, font: QFont, installed: bool) -> QPixmap:
        pal, h, ch = theme.CURRENT, card_height(w), picture_height(w)
        url = cover_url(group)
        pm = self.covers.variant(url, ("card", url, w, ch, dpr),
                                 lambda img: fitted(img, w, ch, dpr, RADIUS - 0.5, top_only=True))
        rating = self.ratings.get(group)
        if rating is None:
            self.ratings.want((group,))                  # (asked once; answers come in a batch)
        where, size = where_text(group), size_text(group)
        key = (group.key, group.title, where, size, w, dpr, pm.cacheKey() if pm else None, installed, pal.accent, pal.bg2, pal.border,
               font.key(), rating and rating["label"])
        card = self._cards.get(key)
        if card is None:
            card = self._cards[key] = self._draw(group, w, h, ch, dpr, pm, font, installed, rating, where, size)
            while len(self._cards) > self.KEPT:
                self._cards.popitem(last=False)
        else:
            self._cards.move_to_end(key)
        return card

    def _draw(self, group, w: int, h: int, ch: int, dpr: float, pm, font: QFont, installed: bool, rating, where: tuple[str, str],
              size: str) -> QPixmap:
        pal = theme.CURRENT
        out = QPixmap(max(1, round(w * dpr)), max(1, round(h * dpr)))
        out.setDevicePixelRatio(dpr)
        out.fill(Qt.transparent)
        p = QPainter(out)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        p.fillPath(outline(QRectF(0, 0, w, h), RADIUS), QColor(pal.bg2))
        if pm is not None:
            p.drawPixmap(QPointF(0, 0), pm)
        else:
            draw_initials(p, QRectF(0, 0, w, ch), group.title, font, RADIUS - 0.5, top_only=True)
        if rating is not None and rating["level"] != "few":
            self._draw_rating(p, w, ch, font, rating)
        left, right = 13.0, w - 13.0
        f = QFont(font)
        f.setPointSizeF(10.4)
        f.setBold(True)
        fm = QFontMetrics(f)
        p.setFont(f)
        p.setPen(QColor(pal.text))
        p.drawText(QRectF(left, ch + 9, right - left, 22), Qt.AlignLeft | Qt.AlignVCenter,
                   fm.elidedText(group.title, Qt.ElideRight, int(right - left)))
        f = QFont(font)
        f.setPointSizeF(9.2)
        fm = QFontMetrics(f)
        line = QRectF(left, ch + 33, right - left, 19)
        tail = "In library" if installed else size
        room = right - left - 15
        if tail:
            tw = fm.horizontalAdvance(tail)
            tail_font = QFont(f)
            if installed:
                tail_font.setBold(True)
                tw = QFontMetrics(tail_font).horizontalAdvance(tail)
            p.setFont(tail_font)
            p.setPen(QColor(pal.success if installed else pal.muted))
            p.drawText(line, Qt.AlignRight | Qt.AlignVCenter, tail)
            room -= tw + 10
        p.setPen(Qt.NoPen)
        color = QColor(theme.SOURCE_COLORS.get(group.sources[0], pal.accent))
        p.setBrush(color)
        p.drawEllipse(QRectF(left, line.center().y() - 4, 8, 8))
        bold = QFont(f)                                   # the site in its colour, the genre as an aside
        bold.setBold(True)
        site = QFontMetrics(bold).elidedText(where[0], Qt.ElideRight, int(max(20, room)))
        p.setFont(bold)
        p.setPen(color)
        p.drawText(line.adjusted(15, 0, 0, 0), Qt.AlignLeft | Qt.AlignVCenter, site)
        used = QFontMetrics(bold).horizontalAdvance(site)
        if room - used > 34:
            p.setFont(f)
            p.setPen(QColor(pal.muted))
            p.drawText(line.adjusted(15 + used, 0, 0, 0), Qt.AlignLeft | Qt.AlignVCenter,
                       fm.elidedText(where[1], Qt.ElideRight, int(room - used)))
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(pal.border), 1))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1, h - 1), RADIUS, RADIUS)
        p.end()
        return out

    @staticmethod
    def _draw_rating(p: QPainter, w: int, ch: int, font: QFont, rating: dict) -> None:
        """How well it runs on Linux (what ProtonDB's players say), in the picture's corner."""
        f = QFont(font)
        f.setPointSizeF(8.2)
        f.setBold(True)
        p.setFont(f)
        bw = QFontMetrics(f).horizontalAdvance(rating["label"]) + 24
        pill = QRectF(w - bw - 8, ch - 28, bw, 20)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(8, 9, 14, 225))
        p.drawRoundedRect(pill, 6, 6)
        p.setBrush(QColor(ratings.LEVEL_COLORS[rating["level"]]))
        p.drawEllipse(QRectF(pill.left() + 7, pill.center().y() - 3, 6, 6))
        p.setPen(QColor("white"))
        p.drawText(pill.adjusted(17, 0, 0, 0), Qt.AlignVCenter | Qt.AlignLeft, rating["label"])


def picture_height(w: int) -> int:
    return round(w * 0.5625)


def card_height(w: int) -> int:
    return picture_height(w) + BODY
