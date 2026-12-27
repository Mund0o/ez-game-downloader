"""Game card grid (model/delegate based, so thousands of items stay smooth)."""

from __future__ import annotations

from PySide6.QtCore import QAbstractListModel, QModelIndex, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QAbstractItemView, QListView, QStyle, QStyledItemDelegate

from ezgd.catalog.models import Game, GameGroup
from ezgd.ui import theme
from ezgd.ui.widgets.game_card import RADIUS, CardPainter, card_height, cover_url, draw_heart, heart_rect, tooltip

CARD_WIDTHS = {"compact": 176, "comfortable": 204, "large": 262}
GAP = 14                                # between cards
GroupRole = Qt.UserRole + 1


class GameListModel(QAbstractListModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.groups: list[GameGroup] = []
        self.rows_of: dict[str | None, list[int]] = {}        # picture → the cards it is on

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.groups)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid() or index.row() >= len(self.groups):
            return None
        g = self.groups[index.row()]
        if role == Qt.DisplayRole:
            return g.title
        if role == GroupRole:
            return g
        if role == Qt.ToolTipRole:
            return tooltip(g)
        return None

    def set_groups(self, groups: list[GameGroup]) -> None:
        self.beginResetModel()
        self.groups = list(groups)
        self.rows_of = {}
        for row, g in enumerate(self.groups):
            self.rows_of.setdefault(cover_url(g), []).append(row)
        self.endResetModel()

    def set_games(self, games: list[Game]) -> None:
        self.set_groups([GameGroup(g.dedup_key, [g]) for g in games])


class GameCardDelegate(QStyledItemDelegate):
    def __init__(self, covers, parent=None):
        super().__init__(parent)
        self.painter = CardPainter(covers)
        self.ratings = self.painter.ratings
        self.installed: set[str] = set()
        self.card_width = CARD_WIDTHS["comfortable"]
        self.fill_width = 0                      # the width that fills its rows (0: card_width)
        self.wished = None                       # group → is it on the wishlist: hearts are shown (None: they are not)

    def card_size(self) -> QSize:
        w = self.fill_width or self.card_width
        return QSize(w + GAP, card_height(w) + GAP)

    def sizeHint(self, option, index) -> QSize:
        return self.card_size()

    def paint(self, p: QPainter, option, index) -> None:
        """The card is kept once drawn (CardPainter); the heart, and the outline of the one under the mouse, come on
        top."""
        group: GameGroup = index.data(GroupRole)
        if group is None:
            return
        r = card_rect(option.rect)
        hover = bool(option.state & QStyle.State_MouseOver)
        dpr = p.device().devicePixelRatioF() if p.device() is not None else 1.0
        card = self.painter.card(group, round(r.width()), dpr, option.font, group.key in self.installed)
        p.drawPixmap(QPointF(round(r.left() * dpr) / dpr, round(r.top() * dpr) / dpr), card)
        lit = hover or bool(option.state & QStyle.State_HasFocus)
        on = self.wished is not None and self.wished(group)
        if not lit and not on:                                    # (nearly every card, at every step of scrolling)
            return
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        if self.wished is not None and (on or hover):
            draw_heart(p, heart_rect(r), on, hover)
        if lit:
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(theme.CURRENT.accent), 1.4 if hover else 1))
            p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), RADIUS, RADIUS)
        p.restore()


def card_rect(cell) -> QRectF:
    """The card in its cell: the space between cards is at its right and below it."""
    return QRectF(cell).adjusted(0, 0, -GAP, -GAP)


class GameGridView(QListView):
    activated_group = Signal(object)
    near_bottom = Signal()

    def __init__(self, covers, parent=None):
        super().__init__(parent)
        self.model_ = GameListModel(self)
        self.setModel(self.model_)
        self.delegate = GameCardDelegate(covers, self)
        self.setItemDelegate(self.delegate)
        self.setViewMode(QListView.IconMode)
        self.setResizeMode(QListView.Adjust)
        self.setMovement(QListView.Static)
        self.setUniformItemSizes(True)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setMouseTracking(True)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.verticalScrollBar().setSingleStep(24)
        self.setSpacing(0)
        self.setCursor(Qt.PointingHandCursor)
        self.clicked.connect(self._emit)
        self.activated.connect(self._emit)
        self.verticalScrollBar().valueChanged.connect(self._check_bottom)
        covers.ready.connect(self._picture_ready)
        self.delegate.ratings.changed.connect(self.viewport().update)

    def _picture_ready(self, url: str) -> None:
        """Only the cards it belongs to are drawn again (pictures arrive by the dozen while one scrolls)."""
        if not self.isVisible():
            return
        for row in self.model_.rows_of.get(url, ()):
            r = self.visualRect(self.model_.index(row))
            if r.intersects(self.viewport().rect()):
                self.viewport().update(r)

    def set_card_size(self, key: str) -> None:
        self.delegate.card_width = CARD_WIDTHS.get(key, CARD_WIDTHS["comfortable"])
        self._fill_rows(force=True)
        self.model_.layoutChanged.emit()

    def _fill_rows(self, force: bool = False) -> None:
        """Cards a little wider so each row fills the width (no empty strip on the right).
        Measured as if the scroll bar shows, so it never flips between two widths."""
        avail = self.width() - self._right_edge()
        n = max(1, avail // (self.delegate.card_width + GAP))
        w = min(int(self.delegate.card_width * 1.45), avail // n - GAP)
        w = max(self.delegate.card_width, w)
        if force or w != self.delegate.fill_width:
            self.delegate.fill_width = w
            if not force:
                self.model_.layoutChanged.emit()

    def _right_edge(self) -> int:
        """What the cards leave free at the right: the scroll bar."""
        bar = self.verticalScrollBar()
        wide = max(bar.sizeHint().width(), self.style().pixelMetric(QStyle.PM_ScrollBarExtent, None, bar))
        return 2 * self.frameWidth() + wide + 2          # (a row that takes the last pixel is wrapped)

    def set_groups(self, groups) -> None:
        """Replace the items but keep the scroll position (incremental loading appends pages)."""
        sb = self.verticalScrollBar()
        pos = sb.value()
        self.model_.set_groups(groups)
        self.delegate.ratings.want(groups)
        if pos:
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0, lambda: sb.setValue(min(pos, sb.maximum())))

    def hide_ids(self, ids: set[str]) -> None:
        """Drop games (by id) that turned out to be withdrawn by their source."""
        groups = []
        for g in self.model_.groups:
            entries = [e for e in g.entries if e.id not in ids]
            if entries:
                groups.append(type(g)(g.key, entries))
        if len(groups) != len(self.model_.groups) or any(
                len(a.entries) != len(b.entries) for a, b in zip(groups, self.model_.groups)):
            self.set_groups(groups)

    def set_installed(self, keys: set[str]) -> None:
        self.delegate.installed = keys
        self.viewport().update()

    def _emit(self, index) -> None:
        g = index.data(GroupRole)
        if g is not None:
            self.activated_group.emit(g)

    def _check_bottom(self, value: int) -> None:
        sb = self.verticalScrollBar()
        if sb.maximum() > 0 and value >= sb.maximum() - 300:
            self.near_bottom.emit()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fill_rows()


class FullGrid(GameGridView):
    """A grid as tall as its cards: the page around it scrolls. With hearts that put a game on the wishlist."""

    heart_clicked = Signal(object)

    def __init__(self, covers, wishes, parent=None):
        super().__init__(covers, parent)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setViewportMargins(0, 0, -GAP, 0)           # the last card's own gap is outside: it ends where the page does
        self.delegate.wished = wishes.has
        wishes.changed.connect(self.viewport().update)
        self.heart_clicked.connect(wishes.toggle)

    def _right_edge(self) -> int:
        return 2 * self.frameWidth() - GAP + 2

    def set_groups(self, groups) -> None:
        super().set_groups(groups)
        self._fit()

    def set_card_size(self, key: str) -> None:
        super().set_card_size(key)
        self._fit()

    def _fit(self) -> None:
        cell = self.delegate.card_size()
        per_row = max(1, (self.width() + GAP) // cell.width())
        rows = -(-len(self.model_.groups) // per_row)
        self.setFixedHeight(max(1, rows * cell.height() + 2))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()

    def wheelEvent(self, event) -> None:
        event.ignore()

    def mouseReleaseEvent(self, e) -> None:
        index = self.indexAt(e.position().toPoint())
        if e.button() == Qt.LeftButton and index.isValid() and \
                heart_rect(card_rect(self.visualRect(index))).adjusted(-3, -3, 3, 3).contains(e.position()):
            self.setState(QAbstractItemView.NoState)
            self.heart_clicked.emit(index.data(GroupRole))
            e.accept()
            return
        super().mouseReleaseEvent(e)
