"""One way to show a game's picture, everywhere: wide art fills its box; a tall cover is shown whole, on its own
blurred colours. A game without a picture gets its initials on a flat tint."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath
from PySide6.QtWidgets import QWidget

from ezgd.ui import theme


def outline(r: QRectF, radius: float, top_only: bool = False) -> QPainterPath:
    path = QPainterPath()
    if top_only:
        # rounded top corners, square bottom edge — one outline drawn with arcs (a union of two shapes sometimes came
        # back as its lower half alone, and every cover lost its top half)
        d = radius * 2
        path.moveTo(r.left(), r.bottom())
        path.lineTo(r.left(), r.top() + radius)
        path.arcTo(QRectF(r.left(), r.top(), d, d), 180, -90)
        path.lineTo(r.right() - radius, r.top())
        path.arcTo(QRectF(r.right() - d, r.top(), d, d), 90, -90)
        path.lineTo(r.right(), r.bottom())
        path.closeSubpath()
    else:
        path.addRoundedRect(r, radius, radius)
    return path


def _blurred(img: QImage, size: QSize) -> QImage:
    """The picture's colours only: made very small and large again (cheap, and as soft as a real blur)."""
    small = img.scaled(QSize(12, 8), Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    middle = small.scaled(QSize(48, 32), Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    return middle.scaled(size, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)


def fitted(img: QImage, w: int, h: int, dpr: float, radius: float = 8, top_only: bool = False) -> QImage:
    """``img`` in a rounded w×h box (built in a worker thread: see CoverCache.variant)."""
    pw, ph = max(1, round(w * dpr)), max(1, round(h * dpr))
    out = QImage(pw, ph, QImage.Format_ARGB32_Premultiplied)
    out.fill(Qt.transparent)
    q = QPainter(out)
    q.setRenderHint(QPainter.Antialiasing)
    q.setRenderHint(QPainter.SmoothPixmapTransform)
    q.setClipPath(outline(QRectF(0, 0, pw, ph), radius * dpr, top_only))
    if img.width() < img.height() * 1.12:
        q.drawImage(0, 0, _blurred(img, QSize(pw, ph)))
        q.fillRect(QRectF(0, 0, pw, ph), QColor(5, 6, 10, 118))
        whole = img.scaled(QSize(pw, ph), Qt.KeepAspectRatio, Qt.SmoothTransformation)
        q.drawImage(QPointF((pw - whole.width()) / 2, (ph - whole.height()) / 2), whole)
    else:
        full = img.scaled(QSize(pw, ph), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        q.drawImage(0, 0, full, (full.width() - pw) // 2, (full.height() - ph) // 2, pw, ph)
    q.end()
    out.setDevicePixelRatio(dpr)
    return out


def initials(title: str) -> str:
    return "".join(x[0] for x in (title or "").split()[:2] if x).upper() or "?"


def draw_initials(p: QPainter, r: QRectF, title: str, font: QFont, radius: float = 8, top_only: bool = False) -> None:
    pal = theme.CURRENT
    p.save()
    p.fillPath(outline(r, radius, top_only), QColor(theme.mix(pal.accent, pal.bg2, 0.22)))
    f = QFont(font)
    f.setPixelSize(max(11, round(r.height() * 0.28)))
    f.setBold(True)
    p.setFont(f)
    p.setPen(QColor(theme.mix(pal.accent, "#ffffff", 0.35)))
    p.drawText(r, Qt.AlignCenter, initials(title))
    p.restore()


class GamePicture(QWidget):
    """A game's picture as a widget: fixed size, takes the cover when it arrives."""

    def __init__(self, covers, w: int, h: int, radius: float = 8, parent: QWidget | None = None):
        super().__init__(parent)
        self.covers, self.radius = covers, radius
        self.url: str | None = None
        self.title = ""
        self.setFixedSize(w, h)
        covers.ready.connect(self._ready)

    def set_game(self, title: str, url: str | None) -> None:
        if (title, url) != (self.title, self.url):
            self.title, self.url = title, url
            self.update()

    def _ready(self, url: str) -> None:
        if url == self.url:
            self.update()

    def paintEvent(self, _e) -> None:                                        # noqa: N802
        w, h, dpr, radius = self.width(), self.height(), self.devicePixelRatioF(), self.radius
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        pm = self.covers.variant(self.url, ("fit", self.url, w, h, dpr, radius),
                                 lambda img: fitted(img, w, h, dpr, radius)) if self.url else None
        if pm is not None:
            p.drawPixmap(QPointF(0, 0), pm)
        else:
            draw_initials(p, QRectF(0, 0, w, h), self.title, self.font(), radius)
        p.end()
