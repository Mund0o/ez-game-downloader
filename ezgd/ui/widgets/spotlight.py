"""Home's big box: one game with a large picture, and what can be done with it."""

from __future__ import annotations

from collections import OrderedDict

from PySide6.QtCore import QEasingCurve, QPointF, QRectF, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QWidget

from ezgd.catalog.models import GameGroup
from ezgd.ui import ratings, theme
from ezgd.ui.icons import icon
from ezgd.ui.widgets.game_card import cover_url, size_text, tooltip
from ezgd.ui.widgets.picture import draw_initials, fitted, outline

PAD = 16
RADIUS = 12


class Spotlight(QWidget):
    activated = Signal(object)
    wish_clicked = Signal(object)

    def __init__(self, covers, installed_fn, wished_fn, reduce_motion_fn, parent: QWidget | None = None):
        super().__init__(parent)
        self.covers = covers
        self._installed, self._wished, self._reduce_motion = installed_fn, wished_fn, reduce_motion_fn
        self.ratings = ratings.store(covers.bridge)
        self._group: GameGroup | None = None
        self._prev_group: GameGroup | None = None
        self._blend = 1.0
        self._hovered = False
        self._over = ""                                   # the button under the mouse: "open", "wish" or ""
        self._rects: dict[str, QRectF] = {}
        self._cache: "OrderedDict[tuple, tuple[QPixmap, dict]]" = OrderedDict()
        self.setFixedHeight(252)
        self.setCursor(Qt.PointingHandCursor)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(200)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(self._on_anim)
        self._anim.finished.connect(self._on_anim_done)

    def fit(self, window_height: int) -> None:
        """As tall as the window has room for: the picture takes about a third of its height."""
        ch = min(max(210, min(400, round(window_height * 0.305))), round(self.width() * 0.44 * 9 / 16))
        h = max(200, ch) + 2 * PAD
        if self.width() > 100 and h != self.height():
            self.setFixedHeight(h)

    def _on_anim(self, val) -> None:
        self._blend = float(val)
        self.update()

    def _on_anim_done(self) -> None:
        self._prev_group = None
        self._blend = 1.0
        self.update()

    def invalidate(self) -> None:
        self._cache.clear()
        self.update()

    def set_group(self, group: GameGroup | None, *, animate: bool = True) -> None:
        old = self._group
        if old is group or (old is not None and group is not None and old.key == group.key
                            and len(old.entries) == len(group.entries)):
            self._group = group
            self.update()
            return
        self._anim.stop()
        self._group = group
        if animate and not self._reduce_motion() and old is not None and group is not None and self.isVisible():
            self._prev_group, self._blend = old, 0.0
            self._anim.start()
        else:
            self._prev_group, self._blend = None, 1.0
            self.update()
        self.setToolTip(tooltip(group) if group is not None else "")

    # ------------------------------------------------------------ drawing
    def _slide(self, group: GameGroup, w: int, h: int, dpr: float, over: str) -> tuple[QPixmap, dict]:
        pal = theme.CURRENT
        installed, wished = group.key in self._installed(), self._wished(group)
        url = cover_url(group)
        ch = h - 2 * PAD
        cw = min(round(ch * 16 / 9), round(w * 0.46))
        pm = self.covers.variant(url, ("stage", url, cw, ch, dpr), lambda img: fitted(img, cw, ch, dpr, 8))
        rating = self.ratings.get(group)
        if rating is None:
            self.ratings.want((group,))
        key = (group.key, group.title, tuple(group.sources), w, h, dpr, pm.cacheKey() if pm else None, installed, wished,
               over, pal.accent, pal.bg2, rating and rating["label"])
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        out = QPixmap(max(1, round(w * dpr)), max(1, round(h * dpr)))
        out.setDevicePixelRatio(dpr)
        out.fill(Qt.transparent)
        p = QPainter(out)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        if pm is not None:
            p.drawPixmap(QPointF(PAD, PAD), pm)
        else:
            draw_initials(p, QRectF(PAD, PAD, cw, ch), group.title, self.font(), 8)
        x = PAD + cw + (20 if w < 1000 else 28)
        rw = w - x - 22

        tf = QFont(self.font())
        tf.setPixelSize(round(max(24, min(44, ch * 0.13))))
        tf.setBold(True)
        tfm = QFontMetrics(tf)
        lines = 1 if tfm.horizontalAdvance(group.title) <= rw else 2
        title_h = tfm.lineSpacing() * lines
        gap = max(16, round(ch * 0.15))
        block = 25 + 12 + title_h + 4 + 22 + gap + 44            # everything next to the picture, centred on it
        y = max(PAD, PAD + (ch - block) / 2)

        self._chips(p, group, x, y, rw, installed, rating)
        y += 25 + 12
        p.setFont(tf)
        p.setPen(QColor(pal.text))
        title = group.title if lines == 1 else tfm.elidedText(group.title, Qt.ElideRight, int(rw * 1.85))
        p.drawText(QRectF(x, y, rw, title_h + 2), Qt.TextWordWrap | Qt.AlignLeft | Qt.AlignTop, title)
        y += title_h + 4
        mf = QFont(self.font())
        mf.setPointSizeF(10.8)
        mf.setBold(True)
        mfm = QFontMetrics(mf)
        p.setFont(mf)
        p.setPen(QColor(theme.mix(pal.accent, "#ffffff", 0.68)))
        about = " · ".join(group.genres[:3]) or group.primary.version or size_text(group)
        p.drawText(QRectF(x, y, rw, 22), Qt.AlignLeft | Qt.AlignVCenter, mfm.elidedText(about, Qt.ElideRight, int(rw)))
        y += 22 + gap
        rects = {}
        for name, text, ic in (("open", "In your library" if installed else "View game & download",
                                "check" if installed else "download"),
                               ("wish", "On your wishlist" if wished else "Wishlist", "heart-filled" if wished else "heart")):
            bw = mfm.horizontalAdvance(text) + 66
            if x + bw > w - PAD:
                continue
            r = QRectF(x, y, bw, 44)
            main = name == "open"
            fill = (pal.accent_hover if over == name else pal.accent) if main else theme.mix(
                pal.accent, pal.bg2, 0.24 if over == name else 0.15)
            p.setPen(Qt.NoPen if main else QPen(QColor(theme.mix(pal.accent, pal.bg2, 0.30)), 1))
            p.setBrush(QColor(fill))
            p.drawRoundedRect(r, 9, 9)
            ipm = icon(ic, "#ffffff" if main else pal.danger if wished else pal.text, 18).pixmap(36, 36)
            p.drawPixmap(QRectF(r.left() + 21, r.center().y() - 9, 18, 18), ipm, QRectF(ipm.rect()))
            p.setFont(mf)
            p.setPen(QColor("#ffffff" if main else pal.text))
            p.drawText(r.adjusted(47, 0, 0, 0), Qt.AlignLeft | Qt.AlignVCenter, text)
            rects[name] = r
            x += bw + 10
        p.end()
        self._cache[key] = out, rects
        while len(self._cache) > 8:
            self._cache.popitem(last=False)
        return out, rects

    def _chips(self, p: QPainter, group: GameGroup, x: float, y: float, rw: float, installed: bool, rating) -> None:
        pal, end = theme.CURRENT, x + rw
        f = QFont(self.font())
        f.setPointSizeF(9.0)
        f.setBold(True)
        fm = QFontMetrics(f)
        p.setFont(f)
        chips = [(theme.source_name(s), theme.SOURCE_COLORS.get(s, pal.accent), pal.bg2) for s in group.sources[:4]]
        if rating is not None and rating["level"] != "few":
            chips.append((rating["label"], ratings.LEVEL_COLORS[rating["level"]], pal.bg2))
        for text, color, _bg in chips:
            bw = fm.horizontalAdvance(text) + 22
            if x + bw > end:
                break
            c = QColor(color)
            r = QRectF(x + 0.5, y + 0.5, bw, 24)
            p.setPen(QPen(QColor(theme.mix(color, pal.bg2, 0.5)), 1))
            p.setBrush(QColor(theme.mix(color, pal.bg2, 0.2)))
            p.drawRoundedRect(r, 8, 8)
            p.setPen(c)
            p.drawText(r, Qt.AlignCenter, text)
            x += bw + 8

    def paintEvent(self, _e) -> None:                                            # noqa: N802
        pal, w, h, dpr = theme.CURRENT, self.width(), self.height(), self.devicePixelRatioF()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(0.5, 0.5, w - 1, h - 1)
        p.fillPath(outline(r, RADIUS), QColor(theme.feature(pal)))
        if self._group is None:
            p.setPen(QColor(pal.muted))
            p.drawText(r, Qt.AlignCenter, "Loading games…")
        else:
            if self._prev_group is not None and self._blend < 0.999:
                p.setOpacity(1.0 - self._blend)
                p.drawPixmap(QPointF(0, 0), self._slide(self._prev_group, w, h, dpr, "")[0])
            pm, self._rects = self._slide(self._group, w, h, dpr, self._over)
            p.setOpacity(self._blend)
            p.drawPixmap(QPointF(0, 0), pm)
            p.setOpacity(1.0)
        p.setPen(QPen(QColor(pal.accent if self.hasFocus() else theme.mix(pal.accent, pal.border, 0.45)
                             if self._hovered else pal.border), 1.3 if self.hasFocus() else 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r, RADIUS, RADIUS)
        p.end()

    # ------------------------------------------------------------ mouse and keys
    def _hover(self, over: str, hovered: bool) -> None:
        if (over, hovered) != (self._over, self._hovered):
            self._over, self._hovered = over, hovered
            self.update()

    def enterEvent(self, e) -> None:                                             # noqa: N802
        self._hover(self._over, True)
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:                                             # noqa: N802
        self._hover("", False)
        super().leaveEvent(e)

    def _at(self, pos) -> str:
        return next((n for n, r in self._rects.items() if r.contains(pos)), "")

    def mouseMoveEvent(self, e) -> None:                                         # noqa: N802
        self._hover(self._at(e.position()), True)
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e) -> None:                                      # noqa: N802
        if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()) and self._group is not None:
            (self.wish_clicked if self._at(e.position()) == "wish" else self.activated).emit(self._group)
            e.accept()
            return
        super().mouseReleaseEvent(e)

    def keyPressEvent(self, e) -> None:                                          # noqa: N802
        if e.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space) and self._group is not None:
            self.activated.emit(self._group)
            e.accept()
            return
        super().keyPressEvent(e)
