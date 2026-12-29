"""The Wishlist tab."""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPainterPath, QPen

from ezgd.ui import theme
from ezgd.ui.couch.keyboard import Keyboard
from ezgd.ui.couch.page import Page
STATUS_TEXT = {"available": "Available", "waiting": "Not on any site yet", "closed": "Guide closed",
               "library": "In your library"}


class WishlistPage(Page):
    def __init__(self, w):
        super().__init__(w)
        self.items: list[dict] = []
        self.loaded = False
        self.focus = 0

    def activate(self) -> None:
        self.reload()

    def reload(self) -> None:
        b = self.w.bridge

        def got(items: list[dict]) -> None:
            order = {"available": 0, "library": 2, "waiting": 1, "closed": 3}
            self.items = sorted(items, key=lambda it: (order.get(it.get("status"), 9), it["title"].casefold()))
            self.loaded = True
            self.focus = max(0, min(self.focus, len(self.items)))
            self.w.covers.load([it["steam_app_id"] for it in self.items if it.get("steam_app_id")])
            self.w.backdrop.refresh()
            self.w.update()
        b.call(b.core.wishlist(), got, lambda e: self.w.actions.fail("Wishlist", e), owner=self.w)

    def _item(self) -> dict | None:
        return self.items[self.focus - 1] if 1 <= self.focus <= len(self.items) else None

    def background(self) -> str | None:
        it = self._item()
        if it is None:
            return None
        a = self.w.covers.art.get(it.get("steam_app_id")) or {}
        return a.get("hero") or it.get("hero_url") or it.get("cover_url")

    def command(self, name: str) -> str | None:
        n = len(self.items)
        if name in ("lt", "rt"):
            self.focus = max(0, min(n, self.focus + (5 if name == "rt" else -5)))
        elif name == "up":
            if self.focus == 0:
                return "top"
            self.focus -= 1
        elif name == "down":
            self.focus = min(n, self.focus + 1)
        elif name == "a":
            self.activate_row()
        elif name == "x" and self._item() is not None:
            self._remove(self._item())
        elif name == "b":
            return "back"
        self.w.backdrop.refresh()
        return None

    def hit(self, idx: int, click: bool) -> None:
        self.focus = idx
        self.w.backdrop.refresh()
        if click:
            self.activate_row()

    def hints(self) -> list[tuple[str, str]]:
        if self.focus == 0:
            return [("a", "Find a game"), ("b", "Back")]
        return [("a", "Options"), ("x", "Remove"), ("b", "Back")]

    def activate_row(self) -> None:
        if self.focus == 0:
            self.w.keyboard = Keyboard(self.w, "Find a game on Steam to wish for", self._steam_search,
                                       done_label="Find")
            return
        it = self._item()
        if it is None:
            return
        rows = []
        for m in [m for m in it.get("matches") or [] if not m.get("withdrawn")][:4]:
            rows.append((f"Open the game page — {theme.source_name(m['source'])}",
                         lambda m=m: self._open(m["game_id"]), "primary",
                         (f"Version {m['version']}" if m.get("version") else m.get("title") or "")))
        rows.append(("Check the sites now", lambda: self._check(it), "ghost", "Looks for it on every site"))
        rows.append(("Remove from wishlist", lambda: self._remove(it), "danger", ""))
        rows.append(("Close", self.w.menus.close, "ghost", ""))
        self.w.menus.menu(it["title"], rows, text=self._status(it))

    def _status(self, it: dict) -> str:
        st = it.get("status")
        if st == "available":
            names = sorted({theme.source_name(m["source"]) for m in it.get("matches") or [] if not m.get("withdrawn")})
            return "Available from " + ", ".join(names)
        if st == "waiting" and it.get("coming_soon"):
            return "Coming soon" + (f" — {it['release_text']}" if it.get("release_text") else "")
        return STATUS_TEXT.get(st, st or "")

    def _open(self, game_id: str) -> None:
        b = self.w.bridge

        def got(games: list) -> None:
            self.w.menus.close()
            if games:
                self.w.open_game(games)
            else:
                self.w.menus.message("Game page not found", "Check the sites again, then try once more.")
        b.call(b.core.games_by_ids([game_id]), got, lambda e: self.w.menus.message("Could not open it", str(e)),
               owner=self.w)

    def _check(self, it: dict) -> None:
        b = self.w.bridge
        self.w.menus.busy("Checking every site…", it["title"])

        def done(_r) -> None:
            self.w.menus.close()
            self.reload()
        b.call(b.core.wishlist_check(it["id"], manual=True), done,
               lambda e: self.w.menus.message("Could not check", str(e)), owner=self.w)

    def _remove(self, it: dict) -> None:
        b = self.w.bridge
        self.w.menus.close()                       # (the game's own menu: now, not whatever is open when it is done)

        def done(_r) -> None:
            self.w.toasts.show("Removed from your wishlist", it["title"])
            self.reload()
        b.call(b.core.wishlist_remove(it["id"]), done, lambda e: self.w.menus.message("Could not remove it", str(e)),
               owner=self.w)

    def _steam_search(self, term: str) -> None:
        if not term:
            return
        b = self.w.bridge
        self.w.menus.busy("Searching Steam…", term)

        def got(res: list[dict]) -> None:
            if not res:
                self.w.menus.message("Nothing found on Steam", f"No game called “{term}”. Try a shorter name.")
                return
            rows = []
            for r in res[:12]:
                price = f"{r['price']:.2f} {r.get('currency') or ''}".strip() if r.get("price") is not None else ""
                rows.append((("♥ " if r.get("wishlisted") else "") + r["name"],
                             lambda r=r: self._add(r), "ghost", "Already on your wishlist" if r.get("wishlisted")
                             else price))
            rows.append(("Close", self.w.menus.close, "ghost", ""))
            self.w.menus.menu(f"Steam: “{term}”", rows, text="Choose the game to add to your wishlist.")
        b.call(b.core.steam_search(term), got, lambda e: self.w.menus.message("Steam search failed", str(e)),
               owner=self.w)

    def _add(self, r: dict) -> None:
        b = self.w.bridge
        self.w.menus.busy("Adding…", r["name"])

        def done(_it) -> None:
            self.w.menus.close()
            self.w.toasts.show("Added to your wishlist", r["name"] + " — the app checks the sites for it.", "success")
            self.reload()
        b.call(b.core.wishlist_add(steam_app_id=r["appid"], title=r["name"]), done,
               lambda e: self.w.menus.message("Could not add it", str(e)), owner=self.w)

    def paint(self, p: QPainter) -> None:
        w = self.w
        s, W, H = self.s, w.width(), w.height()
        y = self._heading(p, "Wishlist", f"{len(self.items)} game{'s' if len(self.items) != 1 else ''} · "
                          "the app checks the sites for them")
        left = 72 * s
        rect = QRectF(left, y + 10 * s, W - 2 * left - 30 * s, H - 76 * s - 20 * s - y - 10 * s)
        row_h = 112 * s
        n = len(self.items) + 1
        target = getattr(self, "_ws_t", 0.0)
        ft = self.focus * (row_h + 12 * s)
        if ft < target:
            target = ft
        elif ft + row_h - target > rect.height():
            target = ft + row_h - rect.height()
        self._ws_t = max(0.0, target)
        off = self._smooth("_ws", self._ws_t)
        p.save()
        p.setClipRect(rect.adjusted(-20 * s, -10 * s, 20 * s, 10 * s), Qt.IntersectClip)
        active = w.zone == "main" and w.overlay is None and w.keyboard is None
        for k in range(n):
            r = QRectF(rect.left(), rect.top() + k * (row_h + 12 * s) - off, rect.width(), row_h)
            if r.bottom() < rect.top() - 20 * s or r.top() > rect.bottom() + 20 * s:
                continue
            focused = active and k == self.focus
            w._hit.append((r, "page", k))
            it = self.items[k - 1] if k else None
            pm, img = None, None
            if it is not None:
                a = w.covers.art.get(it.get("steam_app_id")) or {}
                img = a.get("header") or a.get("wide") or it.get("cover_url")
                th = row_h - 28 * s
                pm = w.images.fill(img, int(th * 460 / 215), int(th), radius=10 * s)
            key = ("wish", k == 0, it and (it["title"], self._status(it), it.get("status")), img if pm else None,
                   focused, round(r.width(), 1), round(row_h, 1), round(s, 3), theme.CURRENT.success,
                   theme.CURRENT.accent)
            m = 4 * s
            w.frames.blit(p, r.left() - m, r.top() - m, key, r.width() + 2 * m, row_h + 2 * m,
                          lambda q, it=it, pm=pm, focused=focused: self._wish_row(
                              q, it, QRectF(m, m, r.width(), row_h), focused, pm))
        p.restore()
        if self.loaded and not self.items:
            p.setFont(w._font(20 * s))
            p.setPen(QColor(255, 255, 255, 160))
            p.drawText(QRectF(left, rect.top() + row_h + 40 * s, W - 2 * left, 40 * s), Qt.AlignLeft | Qt.AlignVCenter,
                       "Nothing here yet. Add a game, or press ♡ on a game's page in the Store.")


    def _wish_row(self, p: QPainter, it: dict | None, r: QRectF, focused: bool, pm) -> None:
        w, s = self.w, self.s
        row_h = r.height()
        path = QPainterPath()
        path.addRoundedRect(r, 18 * s, 18 * s)
        p.fillPath(path, QColor(255, 255, 255, 44 if focused else 18))
        if focused:
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor("white"), 3 * s))
            p.drawPath(path)
        if it is None:
            p.setFont(w._font(26 * s, 800))
            p.setPen(QColor("white"))
            p.drawText(r.adjusted(32 * s, 0, -32 * s, 0), Qt.AlignLeft | Qt.AlignVCenter, "＋   Find a game to add")
            p.setFont(w._font(17 * s, 500))
            p.setPen(QColor(255, 255, 255, 160))
            p.drawText(r.adjusted(32 * s, 0, -32 * s, 0), Qt.AlignRight | Qt.AlignVCenter,
                       "Any game on Steam — also ones not released yet")
            return
        tr = QRectF(r.left() + 14 * s, r.top() + 14 * s, (row_h - 28 * s) * 460 / 215, row_h - 28 * s)
        if pm is not None:
            p.drawImage(tr, pm, QRectF(pm.rect()))
        else:
            tp = QPainterPath()
            tp.addRoundedRect(tr, 10 * s, 10 * s)
            p.fillPath(tp, QColor(255, 255, 255, 20))
        x = tr.right() + 26 * s
        p.setFont(w._font(24 * s, 800))
        p.setPen(QColor("white"))
        p.drawText(QRectF(x, r.top() + 18 * s, r.right() - x - 300 * s, 36 * s), Qt.AlignLeft | Qt.AlignVCenter,
                   QFontMetrics(p.font()).elidedText(it["title"], Qt.ElideRight, int(r.right() - x - 300 * s)))
        p.setFont(w._font(18 * s, 600))
        st = it.get("status")
        color = {"available": theme.CURRENT.success, "library": theme.CURRENT.accent}.get(st)
        p.setPen(QColor(color) if color else QColor(255, 255, 255, 165))
        p.drawText(QRectF(x, r.top() + 58 * s, r.right() - x - 40 * s, 30 * s), Qt.AlignLeft | Qt.AlignVCenter,
                   QFontMetrics(p.font()).elidedText(self._status(it), Qt.ElideRight, int(r.right() - x - 40 * s)))
        if st == "available":
            p.setFont(w._font(14 * s, 800))
            badge = "AVAILABLE"
            bw = QFontMetrics(p.font()).horizontalAdvance(badge) + 28 * s
            br = QRectF(r.right() - bw - 24 * s, r.top() + 20 * s, bw, 30 * s)
            bp = QPainterPath()
            bp.addRoundedRect(br, 15 * s, 15 * s)
            p.fillPath(bp, QColor(theme.CURRENT.success))
            p.setPen(QColor("white"))
            p.drawText(br, Qt.AlignCenter, badge)
