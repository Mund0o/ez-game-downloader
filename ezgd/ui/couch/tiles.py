"""A game's tile: its picture, title and labels, and the glow around the chosen one."""

from __future__ import annotations

import math
import time
from collections import OrderedDict
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetrics, QImage, QPainter, QPainterPath, QPen, QPixmap

from ezgd.ui import theme
from ezgd.ui.couch.part import CouchPart
from ezgd.ui.couch.pictures import Images

if TYPE_CHECKING:
    from ezgd.ui.couch.window import CouchWindow


class Tiles(CouchPart):
    TAG_ROWS = 4

    def __init__(self, w: CouchWindow):
        super().__init__(w)
        self.tag_cache: dict[tuple, QPixmap] = {}
        self.clip = QRectF()                           # what the current frame repaints
        self.focus_rect: QRectF | None = None          # where the focused tile (and its glow) is drawn
        self._waiting: dict[str, QRectF] = {}           # picture url → the tile waiting for it
        self.titled = False                             # the last tile drawn wrote the game's title on itself
        self.bands: OrderedDict = OrderedDict()       # see _copy_tile
        self.shown_pictures: dict[tuple, tuple] = {}     # tile → the picture it showed last

    def drop_caches(self) -> None:
        self.tag_cache.clear()
        self.bands.clear()
        self.shown_pictures.clear()

    def unload_except(self, groups) -> None:
        """Keep only the pictures of these game groups (plus the library's): the Store's far-away pages unload."""
        urls: set[str] = set()
        for g in list(groups) + list(self.w.entries):
            for u in ((self.w.covers.group_capsule(g), g.primary.cover_url) if hasattr(g, "primary") else
                      (self.w.covers.capsule_url(g), g.cover_url, self.w.covers.hero_url(g))):
                if u and not u.startswith("wait:"):
                    urls.add(u)
        for layer in (self.w.backdrop.bg_cur, self.w.backdrop.bg_prev, self.w.backdrop.bg_want):
            if layer and layer[0]:
                urls.add(layer[0])
        self.w.images.keep_only(urls)
        self.shown_pictures = {k: v for k, v in self.shown_pictures.items() if k[1] in urls}
        self.bands.clear()
        self._waiting = {u: r for u, r in self._waiting.items() if u in urls}

    def art_arrived(self, url: str | None) -> None:
        """A picture (or the tile made from it) is ready: repaint just the tile waiting for it."""
        r = self._waiting.pop(url, None) if url else None
        if r is not None:
            self.w.frames.update_area(r)
        else:
            self.w.update()

    def _pill(self, p: QPainter, r: QRectF, text: str, kind: str, focused: bool) -> None:
        s = self.w._s()
        colors = {"play": (theme.CURRENT.success, "white"), "stop": (theme.CURRENT.danger, "white"),
                  "danger": (theme.CURRENT.danger, "white"), "primary": (theme.CURRENT.accent, "white"),
                  "ghost": (QColor(255, 255, 255, 38), "white"), "muted": (QColor(255, 255, 255, 38), "white")}
        bg, fg = colors.get(kind, colors["ghost"])
        path = QPainterPath()
        path.addRoundedRect(r, r.height() / 2, r.height() / 2)
        if focused:
            for k in range(3, 0, -1):
                g = QColor(bg) if kind not in ("ghost", "muted") else QColor(255, 255, 255)
                g.setAlpha(40)
                gp = QPainterPath()
                rr = r.adjusted(-k * 3 * s, -k * 3 * s, k * 3 * s, k * 3 * s)
                gp.addRoundedRect(rr, rr.height() / 2, rr.height() / 2)
                p.fillPath(gp, g)
        c = QColor(bg)
        if kind in ("ghost", "muted") and focused:
            c = QColor(255, 255, 255, 235)
            fg = "#0b0d13"
        p.fillPath(path, c)
        if focused:
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor("white"), 3 * s))
            p.drawPath(path)
        p.setPen(QColor(fg))
        f = self.w._font(r.height() * 0.36, 800)
        p.setFont(f)
        p.drawText(r.adjusted(14 * s, 0, -14 * s, 0), Qt.AlignCenter,
                   QFontMetrics(f).elidedText(text, Qt.ElideRight, int(r.width() - 28 * s)))

    def art_tile(self, p: QPainter, r: QRectF, focused: bool, capsule: str | None, cover: str | None, title: str,
                 badge: tuple[str, str] | None, dim: bool, hit: tuple[str, int],
                 tags: list[tuple[str, str]] | None = None) -> None:
        """A portrait game tile: Steam's capsule when there is one; otherwise the site's cover shown whole (over a
        blur of itself), never stretched or cut off. The picture is one finished pixmap (rounded corners and all,
        see Images.tile); the focused tile is the same pixmap drawn a little bigger. ``tags``: (text, colour)
        pills along the bottom — which sites have the game."""
        s = self.w._s()
        radius = 12 * s
        w, h = max(1, int(round(r.width()))), max(1, int(round(r.height())))
        pad = 20 * s
        area = r.adjusted(-4 * s, -4 * s, 4 * s, 4 * s)          # what this tile covers on screen
        if focused:
            c = r.center()
            area = QRectF(c.x() - w * 1.06 / 2 - pad, c.y() - h * 1.06 / 2 - pad, w * 1.06 + 2 * pad,
                          h * 1.06 + 2 * pad)
            self.focus_rect = area
        elif not self.clip.intersects(area):          # outside the part being repainted: nothing to draw
            self.w._hit.append((r, hit[0], hit[1]))
            return
        if focused:
            grow = 1.0 + 0.06 * self.w.frames.focus_anim
            r = QRectF(c.x() - r.width() * grow / 2, c.y() - r.height() * grow / 2, r.width() * grow,
                       r.height() * grow)
            gw, gh = w * 1.06 + 2 * pad, h * 1.06 + 2 * pad

            def glow(q: QPainter) -> None:
                inner = QRectF(pad, pad, w * 1.06, h * 1.06)
                for k in range(5, 0, -1):
                    g = QColor(theme.CURRENT.accent)
                    g.setAlpha(26)
                    gp = QPainterPath()
                    gp.addRoundedRect(inner.adjusted(-k * 4 * s, -k * 4 * s, k * 4 * s, k * 4 * s),
                                      radius + k * 4 * s, radius + k * 4 * s)
                    q.fillPath(gp, g)
            img, _h = self.w.frames.layer(("glow", w, h, round(s, 3), theme.CURRENT.accent), gw, gh, glow)
            p.drawImage(r.adjusted(-pad, -pad, pad, pad), img, QRectF(img.rect()))
        path = QPainterPath()                           # only the focused tile draws shapes itself
        if focused:
            path.addRoundedRect(r, radius, radius)
        pm, needs_title, key = self.w.images.tile(capsule, cover, w, h, radius, dim)
        ident = (title, cover, w, h, dim)
        prev = self.shown_pictures.get(ident)                   # what this tile showed last (never back to blank)
        if pm is None and prev is not None:
            pm, needs_title, key = prev[0], prev[1], None
        fade = 1.0
        if pm is not None and key is not None and not self.w.reduce_motion:
            fade = min(1.0, (time.monotonic() - self.w.images.ready_since(key)) / Images.FADE)
        under = prev[0] if prev is not None and prev[0] is not pm else None
        if pm is None or fade < 1.0:
            if under is not None:                       # cross-fade from the picture it had
                p.drawImage(r, under, QRectF(under.rect()))
            elif focused:                               # a quiet placeholder (no bright flash)
                p.fillPath(path, QColor(255, 255, 255, 16))
                if dim:
                    p.fillPath(path, QColor(0, 0, 0, 90))
            else:                                       # the same, with its border, drawn once and copied

                def blank(q: QPainter) -> None:
                    bp = QPainterPath()
                    bp.addRoundedRect(QRectF(0.5 * s, 0.5 * s, w - s, h - s), radius, radius)
                    q.fillPath(bp, QColor(255, 255, 255, 16))
                    if dim:
                        q.fillPath(bp, QColor(0, 0, 0, 90))
                    q.setPen(QPen(QColor(255, 255, 255, 40), 1 * s))
                    q.drawPath(bp)
                self.w.frames.blit(p, r.left(), r.top(), ("blank", w, h, dim, round(s, 3)), w, h, blank)
            if fade < 1.0:
                self.w.frames.update_area(area)                  # only this tile, until its picture has faded in
        if pm is None:                                  # its picture is on its way: repaint the tile when it is here
            for url in (capsule, cover):
                if url and not url.startswith("wait:"):
                    self._waiting[url] = area
            if capsule and self.w.images.meta.get(capsule, False) is False:
                self.w.frames.update_area(area, 300)             # waits for Steam's cover only so long (CAPSULE_WAIT)
        if pm is not None and key is not None and fade >= 1.0:
            self.shown_pictures[ident] = (pm, needs_title)
            if len(self.shown_pictures) > 160:
                self.shown_pictures.pop(next(iter(self.shown_pictures)))
        if pm is not None:
            p.setOpacity(fade)
            if focused:
                p.drawImage(r, pm, QRectF(pm.rect()))
            else:                                       # on whole device pixels: a plain copy, no resampling
                dpr = pm.devicePixelRatio()
                pos = QPointF(round(r.left() * dpr) / dpr, round(r.top() * dpr) / dpr)
                if fade < 1.0:
                    p.drawImage(pos, pm)
                else:
                    self._copy_tile(p, pos, pm, radius * dpr)
            p.setOpacity(1.0)
        self.titled = bool(needs_title)                 # (a caption under the tile would say it twice)
        if needs_title:                                  # above the site tags, at most two lines
            f = self.w._font(max(12, r.width() * 0.075), 800)
            lift = self.tag_height(tags) + 8 * s if tags else 0.0
            th = 2 * QFontMetrics(f).lineSpacing()
            tw = r.width() - 20 * s

            def text(q: QPainter, f=f, tw=tw, th=th) -> None:
                q.setPen(QColor("white"))
                q.setFont(f)
                q.drawText(QRectF(0, 0, tw, th), Qt.AlignHCenter | Qt.AlignBottom | Qt.TextWordWrap, title)
            if focused:                                  # changes size while it grows: drawn directly
                text_rect = QRectF(r.left() + 10 * s, r.bottom() - 10 * s - lift - th, tw, th)
                p.save()
                p.translate(text_rect.topLeft())
                text(p)
                p.restore()
            else:
                self.w.frames.blit(p, r.left() + 10 * s, r.bottom() - 10 * s - lift - th,
                                   ("title", title, f.pixelSize(),
                                    round(tw)), tw, th, text)
        if badge:
            bf = self.w._font(12 * s, 800)
            bw = min(QFontMetrics(bf).horizontalAdvance(badge[0]) + 16 * s, r.width() - 16 * s)

            def pill(q: QPainter) -> None:
                br = QRectF(0, 0, bw, 24 * s)
                bp = QPainterPath()
                bp.addRoundedRect(br, 12 * s, 12 * s)
                q.fillPath(bp, QColor(badge[1]))
                q.setPen(QColor("white"))
                q.setFont(bf)
                q.drawText(br, Qt.AlignCenter, QFontMetrics(bf).elidedText(badge[0], Qt.ElideRight,
                                                                           int(br.width() - 8 * s)))
            self.w.frames.blit(p, r.left() + 8 * s, r.top() + 8 * s, ("badge", badge, round(bw), round(s, 3)), bw,
                               24 * s,
                               pill)
        if tags:
            self._tags(p, r, tags, w)
        if focused:                                     # unfocused tiles have their faint border built in
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(255, 255, 255, 255 if focused else 40), (3 if focused else 1) * s))
            p.drawPath(path)
        self.w._hit.append((r, hit[0], hit[1]))

    def _copy_tile(self, p: QPainter, pos: QPointF, pm: QImage, radius_px: float) -> None:
        """A finished tile, fast: only the rows with rounded corners need blending — everything between them is
        opaque and goes out as a plain copy (blending ~30 big tiles per frame was most of a 4K frame)."""
        W, H = pm.width(), pm.height()
        rp = math.ceil(radius_px) + 1
        if self.w.gpu_paint or H <= 2 * rp + 2:          # (the GPU blends a whole texture faster than three pieces)
            p.drawImage(pos, pm)
            return
        ck = (pm.cacheKey(), rp)
        band = self.bands.get(ck)
        if band is None:
            band = pm.copy(0, rp, W, H - 2 * rp).convertToFormat(QImage.Format_RGB32)
            band.setDevicePixelRatio(pm.devicePixelRatio())
            self.bands[ck] = band
            while len(self.bands) > 160:
                self.bands.popitem(last=False)
        else:
            self.bands.move_to_end(ck)
        dpr = pm.devicePixelRatio()
        x, y = pos.x(), pos.y()
        p.drawImage(QRectF(x, y, W / dpr, rp / dpr), pm, QRectF(0, 0, W, rp))
        p.drawImage(QPointF(x, y + rp / dpr), band)
        p.drawImage(QRectF(x, y + (H - rp) / dpr, W / dpr, rp / dpr), pm, QRectF(0, H - rp, W, rp))

    def _tags(self, p: QPainter, r: QRectF, tags: list[tuple[str, str]], base_w: int) -> None:
        """Small coloured pills along the bottom of a tile (what does not fit becomes "+N"), drawn once into a
        pixmap and reused."""
        s = self.w._s()
        key = (tuple(tags), base_w, round(s, 3))
        pm = self.tag_cache.get(key)
        if pm is None:
            pm = self._render_tags(tags, base_w, s)
            if len(self.tag_cache) > 300:
                self.tag_cache.clear()
            self.tag_cache[key] = pm
        dpr = pm.devicePixelRatio()
        h = pm.height() / dpr
        x, y = r.left() + 8 * s, r.bottom() - h - 8 * s
        p.drawPixmap(QPointF(round(x * dpr) / dpr, round(y * dpr) / dpr), pm)

    def _tag_rows(self, tags: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """The pills shown: one per site, at most four; the last says "+N more" when there are more."""
        if len(tags) <= self.TAG_ROWS:
            return list(tags)
        return list(tags[:self.TAG_ROWS - 1]) + [(f"+{len(tags) - self.TAG_ROWS + 1} more", "#475569")]

    def tag_height(self, tags: list[tuple[str, str]]) -> float:
        s = self.w._s()
        n = len(self._tag_rows(tags))
        return n * 24 * s + max(0, n - 1) * 5 * s if n else 0.0

    def _render_tags(self, tags: list[tuple[str, str]], base_w: int, s: float) -> QPixmap:
        """One pill per site, stacked from the bottom of the tile — every site's name stays readable."""
        dpr = self.w.images.dpr()
        f = self.w._font(11.5 * s, 800)
        fm = QFontMetrics(f)
        h, gap = 24 * s, 5 * s
        room = base_w - 16 * s
        rows = self._tag_rows(tags)
        widths = [min(room, fm.horizontalAdvance(t) + 18 * s) for t, _c in rows]
        total_h = len(rows) * h + max(0, len(rows) - 1) * gap
        pm = QPixmap(max(1, round(max(widths or [1]) * dpr)), max(1, round(total_h * dpr)))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.setFont(f)
        y = 0.0
        for (text, color), pw in zip(rows, widths):
            tr = QRectF(0, y, pw, h)
            path = QPainterPath()
            path.addRoundedRect(tr, h / 2, h / 2)
            c = QColor(color)
            c.setAlpha(240)
            p.fillPath(path, c)
            p.setPen(QColor(10, 12, 18) if QColor(color).lightness() > 150 else QColor("white"))
            p.drawText(tr, Qt.AlignCenter, fm.elidedText(text, Qt.ElideRight, int(pw - 12 * s)))
            y += h + gap
        p.end()
        return pm

    def tile(self, p: QPainter, e, r: QRectF, focused: bool, idx: int) -> None:
        ready = self.w.ready(e)
        badge = None
        if e.id in self.w.suspended:
            badge = ("❚❚ SUSPENDED", theme.CURRENT.warning)
        elif e.id in self.w.running:
            badge = ("● PLAYING", theme.CURRENT.success)
        elif (e.release or {}).get("status") == "update":
            badge = ("UPDATE", theme.CURRENT.warning)
        elif not ready:
            badge = (self.w.state_text(e).upper(), "#64748b")
        self.art_tile(p, r, focused, self.w.covers.capsule_url(e), e.cover_url, e.title, badge,
                      not ready and e.id not in self.w.running, ("tile", idx))
