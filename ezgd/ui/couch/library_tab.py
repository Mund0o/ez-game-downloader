"""The Library tab: every game as a grid, in the chosen order."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter

from ezgd.ui.couch.part import CouchPart
from ezgd.ui.couch.words import T_LIBRARY

if TYPE_CHECKING:
    from ezgd.ui.couch.window import CouchWindow


class LibraryTab(CouchPart):
    LIBRARY_SORTS = [("title", "Title A–Z"), ("recent", "Recently played"), ("added", "Recently added"),
                     ("playtime", "Most played")]

    def __init__(self, w: CouchWindow):
        super().__init__(w)
        self.games: list = []

    def sort(self) -> None:
        from ezgd.ui.pages.library import sort_key
        how = self.actions.settings.get("couch_library_sort") or "title"
        self.games = sorted(self.w.entries, key=lambda e: sort_key(e, how))

    def next_order(self) -> None:
        keys = [k for k, _ in self.LIBRARY_SORTS]
        cur = self.actions.settings.get("couch_library_sort") or "title"
        new = keys[(keys.index(cur) + 1) % len(keys)] if cur in keys else keys[0]
        self.actions.settings["couch_library_sort"] = new
        self.bridge.call(self.bridge.core.set_setting("couch_library_sort", new), owner=self.w)
        focus = self.w._focused_entry() if self.w.tab == T_LIBRARY else None
        self.sort()
        if focus is not None:
            self.w.index[T_LIBRARY] = next((i for i, e in enumerate(self.games) if e.id == focus.id), 0)
        self.w.toasts.show("Library order", dict(self.LIBRARY_SORTS)[new] + " (favourites first)")
        self.w.update()

    def _grid_geom(self) -> tuple[float, float, float, int]:
        s, W = self.w._s(), self.w.width()
        tile_h = min(self.w.height() * 0.27, 300 * s)
        tile_w = tile_h * 2 / 3
        gap = 34 * s
        left = 72 * s
        cols = max(1, int((W - 2 * left + gap) // (tile_w + gap)))
        return tile_w, tile_h, gap, cols

    def grid_cols(self) -> int:
        return self._grid_geom()[3]

    def paint(self, p: QPainter) -> None:
        s, W, H = self.w._s(), self.w.width(), self.w.height()
        items = self.w._items(T_LIBRARY)
        tile_w, tile_h, gap, cols = self._grid_geom()
        top = 96 * s + 100 * s                    # room for the heading and a focused tile's glow
        bottom = H - 76 * s
        left = 72 * s
        gx = left + 6 * s
        hgap = gap
        if cols > 1 and len(items) >= cols:              # a full row: spread the columns edge to edge
            hgap = (W - 2 * left - 12 * s - cols * tile_w) / (cols - 1)
        p.setFont(self.w._font(34 * s, 900))
        p.setPen(QColor("white"))
        p.drawText(QRectF(left, 96 * s + 8 * s, W, 50 * s), Qt.AlignLeft | Qt.AlignVCenter, "Library")
        hw = QFontMetrics(p.font()).horizontalAdvance("Library")
        p.setFont(self.w._font(18 * s, 600))
        p.setPen(QColor(255, 255, 255, 160))
        ready = sum(1 for e in items if self.w.ready(e))
        p.drawText(QRectF(left + hw + 28 * s, 96 * s + 8 * s, W, 50 * s), Qt.AlignLeft | Qt.AlignVCenter,
                   f"{len(items)} games · {ready} ready to play")
        if not items:
            p.setFont(self.w._font(22 * s))
            p.setPen(QColor(255, 255, 255, 170))
            p.drawText(QRectF(left, top + 20 * s, W - 2 * left, 40 * s), Qt.AlignLeft | Qt.AlignVCenter,
                       "No games yet — find one in the Store tab.")
            return
        i = self.w.index[T_LIBRARY]
        row = i // cols
        row_h = tile_h + gap + 30 * s
        view = bottom - top - 20 * s
        target = self.w._scroll_target[1]
        row_top, row_bottom = row * row_h, row * row_h + tile_h + 50 * s
        if row_top < target:
            target = row_top
        elif row_bottom - target > view:
            target = row_bottom - view
        self.w._scroll_target[1] = max(0.0, target)
        off = self.w._scroll[1] = self.w.frames.ease("library", self.w._scroll[1], self.w._scroll_target[1])
        p.save()
        p.setClipRect(QRectF(0, top - 40 * s, W, bottom - top + 40 * s), Qt.IntersectClip)
        focused_draw = None
        for k, e in enumerate(items):
            rr, cc = divmod(k, cols)
            x = gx + cc * (tile_w + hgap)
            y = top + rr * row_h - off
            if y > bottom or y + tile_h < top - 40 * s:
                continue
            r = QRectF(x, y, tile_w, tile_h)
            if k == i and self.w.zone == "main" and self.w.overlay is None:
                focused_draw = (e, r, k)
                continue
            self.w.tiles.tile(p, e, r, False, k)
        if focused_draw is not None:
            self.w.tiles.titled = False
            self.w.tiles.tile(p, *focused_draw[:2], True, focused_draw[2])
            e, r, _k = focused_draw
            if not self.w.tiles.titled:                         # (a tile showing its title itself: not twice)
                p.setFont(self.w._font(17 * s, 700))
                p.setPen(QColor("white"))
                p.drawText(QRectF(r.left() - 30 * s, r.bottom() + 16 * s, r.width() + 60 * s, 26 * s),
                           Qt.AlignCenter,
                           QFontMetrics(p.font()).elidedText(e.title, Qt.ElideRight, int(r.width() + 60 * s)))
        p.restore()
