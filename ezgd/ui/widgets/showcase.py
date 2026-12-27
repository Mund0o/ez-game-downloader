"""Home's newest games: the spotlight with a row of cards under it, moving on by itself."""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QPushButton, QVBoxLayout, QWidget

from ezgd.catalog.models import GameGroup
from ezgd.ui import theme
from ezgd.ui.widgets.common import button, label
from ezgd.ui.widgets.game_card import RADIUS, CardPainter, card_height, cover_url, tooltip
from ezgd.ui.widgets.game_grid import GameListModel
from ezgd.ui.widgets.page_head import Heading
from ezgd.ui.widgets.spotlight import Spotlight

SHELF_WIDTHS = {"compact": 176, "comfortable": 200, "large": 240}
ROTATE_MS = 3000
USER_HOLD_MS = 4800
MAX_SHOWCASE = 24


class _PageDots(QWidget):
    """Clickable capsule indicator pills for the auto-rotating showcase pages."""

    page_clicked = Signal(int)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._count = 1
        self._current = 0
        self._hover = -1
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(20)
        self._sync_width()

    def set_pages(self, count: int, current: int) -> None:
        count = max(1, count)
        current = max(0, min(count - 1, current))
        if (count, current) == (self._count, self._current):
            return
        self._count = count
        self._current = current
        self._sync_width()
        self.update()

    def _sync_width(self) -> None:
        w = 24 + max(0, self._count - 1) * 8 + max(0, self._count - 1) * 6 + 4
        self.setFixedWidth(max(28, w))
        self.setVisible(self._count > 1)

    def _rects(self) -> list[QRectF]:
        rects: list[QRectF] = []
        x = 2.0
        y = (self.height() - 7.0) / 2.0
        for i in range(self._count):
            w = 22.0 if i == self._current else 7.0
            rects.append(QRectF(x, y, w, 7.0))
            x += w + 6.0
        return rects

    def _hit(self, pos) -> int:
        pt = QPointF(pos)
        for i, r in enumerate(self._rects()):
            if r.adjusted(-3, -5, 3, 5).contains(pt):
                return i
        return -1

    def mouseMoveEvent(self, e) -> None:
        h = self._hit(e.position())
        if h != self._hover:
            self._hover = h
            self.update()
        super().mouseMoveEvent(e)

    def leaveEvent(self, e) -> None:
        if self._hover != -1:
            self._hover = -1
            self.update()
        super().leaveEvent(e)

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            h = self._hit(e.position())
            if h >= 0:
                self.page_clicked.emit(h)
                e.accept()
                return
        super().mousePressEvent(e)

    def paintEvent(self, _e) -> None:
        pal = theme.CURRENT
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        for i, r in enumerate(self._rects()):
            if i == self._current:
                c = QColor(pal.accent)
            elif i == self._hover:
                c = QColor(pal.muted)
            else:
                c = QColor(pal.border)
                c.setAlpha(210)
            p.setBrush(c)
            p.drawRoundedRect(r, 3.5, 3.5)
        p.end()


class _ShelfStrip(QWidget):
    """Centered, scrollbar-free row of complete game cards.

    Hovering a card NEVER changes the highlighted/spotlighted game; only clicking another card selects it,
    and clicking the already-highlighted card opens its details dialog.
    """

    card_clicked = Signal(int)
    layout_metrics_changed = Signal()

    GAP = 14

    def __init__(self, covers, installed_fn, parent: QWidget | None = None):
        super().__init__(parent)
        self.covers = covers
        self._installed = installed_fn
        self.painter = CardPainter(covers)
        self._items: list[GameGroup] = []
        self._active = 0
        self._hover_slot = -1
        self._card_key = "comfortable"
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self._sync_height()

    def set_card_size(self, key: str) -> None:
        if key not in SHELF_WIDTHS:
            key = "comfortable"
        if key != self._card_key:
            self._card_key = key
            self._sync_height()
            self.layout_metrics_changed.emit()
            self.update()

    def set_state(self, items: list[GameGroup], active: int) -> None:
        self._items = items
        self._active = max(0, min(active, len(items) - 1)) if items else 0
        self._sync_tooltip()
        self.update()

    def cols(self) -> int:
        """As many as fit, five at most (six on a wide window); the row is always filled from edge to edge."""
        base = SHELF_WIDTHS[self._card_key]
        most = 6 if self.width() >= 1400 and self._card_key != "large" else 5
        return max(1, min(most, (max(240, self.width()) + self.GAP) // (base + self.GAP)))

    def _card_dims(self) -> tuple[int, int]:
        c = self.cols()
        w = max(150, (max(240, self.width()) - (c - 1) * self.GAP) // c)
        return w, card_height(w)

    def _sync_height(self) -> None:
        self.setFixedHeight(self._card_dims()[1] + 4)

    def page_slice(self) -> tuple[int, list[GameGroup]]:
        total = len(self._items)
        if total == 0:
            return 0, []
        c = self.cols()
        if total <= c:
            return 0, self._items
        start = min((self._active // c) * c, total - c)
        return start, self._items[start:start + c]

    def _slot_rects(self) -> list[tuple[int, QRectF]]:
        start, vis = self.page_slice()
        if not vis:
            return []
        w, h = self._card_dims()
        return [(start + i, QRectF(i * (w + self.GAP), 2.0, w, h)) for i in range(len(vis))]

    def _hit_slot(self, pos) -> tuple[int, int]:
        pt = QPointF(pos)
        for s, (gidx, r) in enumerate(self._slot_rects()):
            if r.adjusted(-2, -4, 2, 10).contains(pt):
                return s, gidx
        return -1, -1

    def _sync_tooltip(self) -> None:
        rects = self._slot_rects()
        if 0 <= self._hover_slot < len(rects):
            gidx = rects[self._hover_slot][0]
            if 0 <= gidx < len(self._items):
                self.setToolTip(tooltip(self._items[gidx]))
                return
        self.setToolTip("")

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._sync_height()
        self.layout_metrics_changed.emit()

    def mouseMoveEvent(self, e) -> None:
        slot, _gidx = self._hit_slot(e.position())
        if slot != self._hover_slot:
            self._hover_slot = slot
            self._sync_tooltip()
            self.update()
        super().mouseMoveEvent(e)

    def leaveEvent(self, e) -> None:
        if self._hover_slot != -1:
            self._hover_slot = -1
            self.setToolTip("")
            self.update()
        super().leaveEvent(e)

    def mouseReleaseEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            _slot, gidx = self._hit_slot(e.position())
            if gidx >= 0:
                self.card_clicked.emit(gidx)
                e.accept()
                return
        super().mouseReleaseEvent(e)

    def paintEvent(self, _e) -> None:                                            # noqa: N802
        pal, (w, _h), dpr = theme.CURRENT, self._card_dims(), self.devicePixelRatioF()
        installed = self._installed()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        for slot, (gidx, rect) in enumerate(self._slot_rects()):
            group = self._items[gidx]
            p.drawPixmap(QPointF(round(rect.left() * dpr) / dpr, rect.top()),
                         self.painter.card(group, w, dpr, self.font(), group.key in installed))
            active = gidx == self._active                     # (the mouse over one never takes the accent from it)
            color = pal.accent if active else theme.mix(pal.muted, pal.border, 0.6) if slot == self._hover_slot \
                else pal.border
            p.setPen(QPen(QColor(color), 2.0 if active else 1.0))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), RADIUS, RADIUS)
        p.end()


class GameShowcase(QWidget):
    """Auto-rotating, scrollbar-free centerpiece (Spotlight Stage + centered card row)."""

    activated_group = Signal(object)

    def __init__(self, actions, title_text: str = "Recently added",
                 trailing_button: tuple[str, str, object] | None = None,
                 parent: QWidget | None = None):
        super().__init__(parent)
        self.actions = actions
        self.covers = actions.covers
        self.model_ = GameListModel(self)
        self._installed_keys: set[str] = set()
        self.index = 0
        self._pinned = False
        self._last_wheel = 0.0

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        head = Heading(title_text)
        hdr, self.title_label, self.note_label = head.lay, head.title, head.note
        self.counter = label("", "small")
        hdr.addWidget(self.counter, 0, Qt.AlignVCenter)

        self.dots = _PageDots(self)
        self.dots.page_clicked.connect(self._jump_page)
        hdr.addWidget(self.dots, 0, Qt.AlignVCenter)

        self.prev_btn = self._step_btn("back", "Previous game (or Shift + mouse wheel)", -1)
        self.next_btn = self._step_btn("next", "Next game (or Shift + mouse wheel)", 1)
        hdr.addWidget(self.prev_btn, 0, Qt.AlignVCenter)
        hdr.addWidget(self.next_btn, 0, Qt.AlignVCenter)
        if trailing_button is not None:
            b_text, b_icon, b_cb = trailing_button
            hdr.addWidget(button(b_text, b_icon, on_click=b_cb), 0, Qt.AlignVCenter)
        lay.addWidget(head)

        self.stage = Spotlight(self.covers, lambda: self._installed_keys, actions.wishes.has, self._reduce_motion, self)
        self.stage.activated.connect(self.activated_group.emit)
        self.stage.wish_clicked.connect(actions.wishes.toggle)
        actions.wishes.changed.connect(self.stage.invalidate)
        lay.addWidget(self.stage)

        self.shelf = _ShelfStrip(self.covers, lambda: self._installed_keys, self)
        self.shelf.card_clicked.connect(self._on_card_clicked)
        self.shelf.layout_metrics_changed.connect(self._sync_controls)
        lay.addWidget(self.shelf)

        self.auto_timer = QTimer(self)
        self.auto_timer.setInterval(ROTATE_MS)
        self.auto_timer.timeout.connect(self._auto_step)

        self.covers.ready.connect(self._on_media_updated)
        self.stage.ratings.changed.connect(self._on_media_updated)
        self._sync_view(animate=False)

    def _step_btn(self, icon_name: str, tip: str, delta: int) -> QPushButton:
        b = button("", icon_name, tooltip=tip, on_click=lambda: self.step(delta, by_user=True))
        b.setAccessibleName(tip.split(" (")[0])
        b.setFixedSize(34, 34)
        b.setStyleSheet("padding: 0px;")
        return b

    def _reduce_motion(self) -> bool:
        return bool(self.actions.settings.get("reduce_motion"))

    def visible_items(self) -> list[GameGroup]:
        return self.model_.groups[:MAX_SHOWCASE]

    def _on_media_updated(self, *_args) -> None:
        self.stage.invalidate()
        self.shelf.update()

    def _prefetch_neighbors(self) -> None:
        items = self.visible_items()
        if not items:
            return
        for off in (0, 1, 2):
            u = cover_url(items[(self.index + off) % len(items)])
            if u:
                self.covers.get(u)

    def _sync_timer(self, *, hold_user: bool = False) -> None:
        win = self.window()
        minimized = bool(win is not None and win.isMinimized())
        should_run = (self.isVisible() and not minimized
                      and not self._reduce_motion() and len(self.visible_items()) > 1)
        if should_run:
            if hold_user:
                self.auto_timer.start(USER_HOLD_MS)
            elif not self.auto_timer.isActive():
                self.auto_timer.start(ROTATE_MS)
        else:
            self.auto_timer.stop()

    def _auto_step(self) -> None:
        if not self.isVisible() or (self.window() is not None and self.window().isMinimized()):
            self.auto_timer.stop()
            return
        if self.auto_timer.interval() != ROTATE_MS:
            self.auto_timer.setInterval(ROTATE_MS)
        self.step(1, by_user=False)

    def step(self, delta: int, *, by_user: bool = True) -> None:
        items = self.visible_items()
        if not items:
            return
        self.set_index((self.index + delta) % len(items), by_user=by_user)

    def _jump_page(self, page: int) -> None:
        items = self.visible_items()
        if not items:
            return
        c = self.shelf.cols()
        self.set_index(min(len(items) - 1, page * c), by_user=True)

    def _on_card_clicked(self, idx: int) -> None:
        """Clicking another card selects/spotlights it; clicking the already-highlighted card opens details."""
        items = self.visible_items()
        if not (0 <= idx < len(items)):
            return
        if idx != self.index:
            self.set_index(idx, by_user=True, animate=True)
        else:
            self.activated_group.emit(items[idx])

    def set_index(self, idx: int, *, by_user: bool = False, animate: bool = True) -> None:
        items = self.visible_items()
        if not items:
            self.index = 0
            self._sync_view(animate=False)
            return
        idx = max(0, min(len(items) - 1, idx))
        self._pinned = True
        changed = idx != self.index
        self.index = idx
        self._sync_view(animate=animate and changed, hold_user=by_user)

    def _sync_controls(self) -> None:
        items = self.visible_items()
        n = len(items)
        c = self.shelf.cols()
        pages = max(1, math.ceil(n / c)) if n else 1
        cur_page = min(pages - 1, self.index // c) if n else 0
        self.dots.set_pages(pages, cur_page)
        self.counter.setText(f"{self.index + 1} of {n}" if n > 1 else "")
        many = n > 1
        self.prev_btn.setEnabled(many)
        self.next_btn.setEnabled(many)

    def _sync_view(self, *, animate: bool = True, hold_user: bool = False) -> None:
        items = self.visible_items()
        group = items[self.index] if items and 0 <= self.index < len(items) else None
        self.stage.set_group(group, animate=animate)
        self.shelf.set_state(items, self.index)
        self._sync_controls()
        self._prefetch_neighbors()
        self._sync_timer(hold_user=hold_user)

    def set_groups(self, groups: list[GameGroup]) -> None:
        prev = self.visible_items()
        keep_key = prev[self.index].key if (self._pinned and prev and 0 <= self.index < len(prev)) else None
        self.model_.set_groups(groups)
        items = self.visible_items()
        self.stage.ratings.want(items)
        if keep_key is not None:
            found = next((i for i, g in enumerate(items) if g.key == keep_key), None)
            self.index = found if found is not None else min(self.index, max(0, len(items) - 1))
        else:
            self.index = 0
        self._sync_view(animate=False)

    def set_card_size(self, key: str) -> None:
        self.shelf.set_card_size(key)
        self._sync_timer()

    def hide_ids(self, ids: set[str]) -> None:
        groups = []
        for g in self.model_.groups:
            entries = [e for e in g.entries if e.id not in ids]
            if entries:
                groups.append(type(g)(g.key, entries))
        if len(groups) != len(self.model_.groups) or any(
                len(a.entries) != len(b.entries) for a, b in zip(groups, self.model_.groups)):
            self.set_groups(groups)

    def set_installed(self, keys: set[str]) -> None:
        self._installed_keys = set(keys)
        self.stage.invalidate()
        self.shelf.update()

    def fit(self, window_height: int) -> None:
        self.stage.fit(window_height)

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self._sync_controls()
        self._sync_timer()

    def hideEvent(self, e) -> None:
        self.auto_timer.stop()
        super().hideEvent(e)

    def keyPressEvent(self, e) -> None:
        if e.key() == Qt.Key_Left:
            self.step(-1, by_user=True)
            e.accept()
            return
        if e.key() == Qt.Key_Right:
            self.step(1, by_user=True)
            e.accept()
            return
        super().keyPressEvent(e)

    def wheelEvent(self, event) -> None:
        """Plain vertical wheel scrolls the page; Shift+wheel or sideways swipe steps the showcase."""
        dx, dy = event.angleDelta().x(), event.angleDelta().y()
        shift = bool(event.modifiers() & Qt.ShiftModifier)
        if shift or abs(dx) > abs(dy):
            delta = dy if (shift and abs(dy) > abs(dx)) else dx
            now = time.monotonic()
            if delta != 0 and now - self._last_wheel >= 0.16:
                self._last_wheel = now
                self.step(-1 if delta > 0 else 1, by_user=True)
            event.accept()
            return
        event.ignore()

