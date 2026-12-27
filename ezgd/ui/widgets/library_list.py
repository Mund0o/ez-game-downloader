"""The Library's list: a game's picture, its name and how it stands."""

from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QStyle, QStyledItemDelegate

from ezgd.ui import theme
from ezgd.ui.widgets.picture import draw_initials, fitted

ROW_H = 61
PICTURE = (80, 45)


class LibraryRows(QStyledItemDelegate):
    """``page``: has ``entries``, ``_status_text(e)`` and ``_entry_status_color(e)``."""

    def __init__(self, page):
        super().__init__(page.list)
        self.page = page

    def sizeHint(self, _option, _index) -> QSize:                                # noqa: N802
        return QSize(180, ROW_H)

    def paint(self, p: QPainter, option, index) -> None:
        e = self.page.entries.get(index.data(Qt.UserRole))
        if e is None:
            return
        pal = theme.CURRENT
        chosen = bool(option.state & QStyle.State_Selected)
        r = QRectF(option.rect).adjusted(0.5, 1.5, -0.5, -1.5)
        dpr = p.device().devicePixelRatioF() if p.device() is not None else 1.0
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        if chosen or option.state & QStyle.State_MouseOver:
            p.setBrush(QColor(theme.mix(pal.accent, pal.bg2, 0.25) if chosen else pal.bg3))
            p.setPen(QPen(QColor(theme.mix(pal.accent, pal.bg2, 0.7) if chosen else pal.border), 1))
            p.drawRoundedRect(r, 9, 9)
        tw, th = PICTURE
        box = QRectF(r.left() + 6, r.center().y() - th / 2, tw, th)
        pm = self.page.actions.covers.variant(
            e.cover_url, ("fit", e.cover_url, tw, th, dpr, 6),
            lambda img: fitted(img, tw, th, dpr, 6)) if e.cover_url else None
        if pm is not None:
            p.drawPixmap(box.topLeft(), pm)
        else:
            draw_initials(p, box, e.title, option.font, 6)

        x, right = box.right() + 12, r.right() - 8
        if e.favorite:
            p.setPen(QColor(pal.warning))
            p.drawText(QRectF(right - 14, r.top() + 8, 14, 20), Qt.AlignRight | Qt.AlignVCenter, "★")
            right -= 18
        f = QFont(option.font)
        f.setPointSizeF(10)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor(pal.text))
        p.drawText(QRectF(x, r.top() + 8, right - x, 20), Qt.AlignLeft | Qt.AlignVCenter,
                   QFontMetrics(f).elidedText(e.title, Qt.ElideRight, int(right - x)))
        y = r.top() + 30
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(self.page._entry_status_color(e)))
        p.drawEllipse(QRectF(x, y + 5.5, 7, 7))
        f = QFont(option.font)
        f.setPointSizeF(9.2)
        p.setFont(f)
        p.setPen(QColor(pal.muted))
        p.drawText(QRectF(x + 14, y, r.right() - 8 - x - 14, 18), Qt.AlignLeft | Qt.AlignVCenter,
                   self.page._status_text(e))
        p.restore()
