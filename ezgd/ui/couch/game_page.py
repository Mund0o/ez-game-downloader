"""A game's page: its text and the ways to download it."""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter

from ezgd.catalog import english
from ezgd.core.fsutil import format_bytes
from ezgd.ui import theme
from ezgd.ui.couch.page import Item, Page
from ezgd.ui.couch.start_download import open_browser, start_download, start_download_set
from ezgd.ui.couch.text import wrap_lines


class GamePage(Page):
    """A game from the sites: what it is, where it comes from, and every way to download it."""

    def __init__(self, w, games: list, update: dict | None = None):
        super().__init__(w)
        self.games = list(games)
        self.cur = 0
        self.game = self.games[0] if self.games else None
        self.update_info = update
        self.loading = False
        self.error = ""
        self.items: list[Item] = []
        self.focus = 0
        self.wishlisted: bool | None = None
        self.steam_base: dict | None = None
        self.linux: dict | None = None
        self._settled = False
        self._gen = 0

    def activate(self) -> None:
        if self.game is not None and not self.loading and not self.items and not self.error:
            self.load(self.game)
            b = self.w.bridge
            b.call(b.core.related(self.games[0].id), self._related, lambda _e: None, owner=self.w)

    def _related(self, related: list) -> None:
        known = {g.id for g in self.games}
        new = [g for g in related if g.id not in known]
        if new:
            self.games += new
            self.w.covers.load([g.steam_app_id for g in new if g.steam_app_id])
            self._build()
            self.w.backdrop.refresh()
            self.w.update()

    def load(self, game, force: bool = False) -> None:
        self.game = game
        self.loading = True
        self.error = ""
        self.steam_base = None
        self.wishlisted = None
        self.linux = None
        self.text = ""                       # the game's text, when the page itself has it in Russian
        self._settled = False
        self._gen += 1
        gen = self._gen
        b = self.w.bridge
        self._build()
        self.w.covers.load([game.steam_app_id] if game.steam_app_id else [])

        def loaded(g) -> None:
            if gen != self._gen:
                return
            self.loading = False
            self.game = g
            self.games[self.cur] = g
            self.w.covers.load([g.steam_app_id] if g.steam_app_id else [])
            b.call(b.core.linux_ratings([(self._app_id(), g.title)]),
                   lambda r: gen == self._gen and (setattr(self, "linux", r[0] if r else None), self.w.update()),
                   lambda _e: None, owner=self.w)
            if g.extra.get("steam_base_game"):
                b.call(b.core.steam_base_info(g.id), lambda info: self._base(gen, info), lambda _e: None,
                       owner=self.w)
            self.text = ""
            if english.description(g) is None:  # Russian: shown once it is English, or as it is if it cannot be
                b.call(b.core.english.description(g.id), lambda t: self._english(gen, t or g.description),
                       lambda _e: self._english(gen, g.description), owner=self.w)
            self._build()
            self.w.backdrop.refresh()
            self.w.update()

        def failed(e) -> None:
            if gen != self._gen:
                return
            self.loading = False
            self.error = str(e) or type(e).__name__
            self._build()
            self.w.update()
        b.call(b.core.details(game.id, force), loaded, failed, owner=self.w)
        b.call(b.core.wishlist_item_for(game.id), lambda it: self._wish(gen, it is not None), lambda _e: None,
               owner=self.w)

    def _english(self, gen: int, text: str) -> None:
        if gen == self._gen:
            self.text = text
            self.w.update()

    def _base(self, gen: int, info) -> None:
        if gen == self._gen:
            self.steam_base = info
            self._build()
            self.w.update()

    def _wish(self, gen: int, on: bool) -> None:
        if gen == self._gen:
            self.wishlisted = on
            self._build()
            self.w.update()

    def _app_id(self) -> int | None:
        if self.game is not None and self.game.steam_app_id:
            return self.game.steam_app_id
        found = next((g.steam_app_id for g in self.games if g.steam_app_id), None)
        return found or (self.w.covers.title_apps.get(self.games[0].dedup_key) if self.games else None)

    def background(self) -> str | None:
        if self.game is None:
            return None
        a = self.w.covers.art.get(self._app_id()) or {}
        return a.get("hero") or a.get("wide") or self.game.cover_url

    def switch_source(self, d: int) -> None:
        if len(self.games) < 2:
            return
        self.cur = (self.cur + d) % len(self.games)
        self.load(self.games[self.cur])

    # ------------------------------------------------------------- items
    def _build(self) -> None:
        from ezgd.catalog.models import MethodKind
        from ezgd.installation.volumes import volume_info
        from ezgd.sources.hosts import browser_url
        g = self.game
        items: list[Item] = []
        if g is None:
            self.items = items
            return
        if len(self.games) > 1:
            items.append(Item(f"From {theme.source_name(g.source)}", lambda: self.switch_source(1),
                              f"{len(self.games)} sites have this game — left / right to switch", "choice",
                              f"{self.cur + 1} of {len(self.games)}", left=lambda: self.switch_source(-1),
                              right=lambda: self.switch_source(1)))
        methods = [] if self.loading else (g.download_methods or [])
        if not self.loading and not self.error and not g.withdrawn:
            if self.steam_base and not self.steam_base.get("installed"):
                items.append(Item(f"Install “{self.steam_base['name']}” in Steam (free)", self._install_base,
                                  "Only the fix is offered here — install the game in Steam first", "primary"))
            groups: dict[tuple[str, str], list[tuple[int, int]]] = {}
            for i, m in enumerate(methods):
                v = volume_info(m.file_name or m.label.split("—")[-1].strip())
                if v is not None:
                    groups.setdefault((m.label.split("—")[0].strip(), v.set_key), []).append((v.index, i))
            in_sets: set[int] = set()
            for (host, _key), parts in groups.items():
                if len(parts) < 2:
                    continue
                idx = [i for _, i in sorted(parts)]
                if all(methods[i].supported for i in idx):
                    in_sets.update(idx)
                    total = sum(methods[i].size_bytes or 0 for i in idx)
                    items.append(Item(f"Download all {len(idx)} parts — {host}",
                                      lambda idx=idx, host=host: start_download_set(self.w, g, idx, host),
                                      "In the app" + (f" · {format_bytes(total)}" if total else "")
                                      + " · installed when the last part is in", "primary"))
            for i, m in enumerate(methods):
                if i in in_sets:
                    continue
                size = f" · {format_bytes(m.size_bytes)}" if m.size_bytes else ""
                if m.supported and m.kind in (MethodKind.TORRENT, MethodKind.DIRECT):
                    kind = "Torrent" if m.kind == MethodKind.TORRENT else "Direct download"
                    items.append(Item(f"Download — {m.label}", lambda i=i: start_download(self.w, g, i),
                                      f"{kind} in the app{size}" + (f" · {m.note}" if m.note else ""), "primary"))
                else:
                    from ezgd.sources.hosts import refresh_method
                    refresh_method(m)
                    target = browser_url(m, g.url)
                    items.append(Item(f"Download in the browser — {m.label}",
                                      lambda m=m, t=target: open_browser(self.w, g, m, t),
                                      f"Needs a browser (captcha or sign-in){size} — the file then joins your Library"))
        if not self.loading and not self.error:
            if self.wishlisted is not None:
                items.append(Item("♥  On your wishlist" if self.wishlisted else "♡  Add to wishlist",
                                  self._toggle_wish, "A removes it" if self.wishlisted else
                                  "The app tells you when a site has it or a newer version", "toggle",
                                  "on" if self.wishlisted else "off"))
        if self.error:
            items.append(Item("Try again", lambda: self.load(self.game, True), self.error[:120], "primary"))
        items.append(Item("Back", self.w.pop_page))
        old_item = self.items[self.focus] if 0 <= self.focus < len(self.items) else None
        old = old_item.label if old_item is not None else None
        settled = not self.loading
        self.items = items
        same = next((k for k, it in enumerate(items) if it.label == old), None)
        if old_item is not None and old_item.kind == "choice":     # switching sites: stay on the switch
            same = next((k for k, it in enumerate(items) if it.kind == "choice"), same)
        elif same is None or old == "Back" or (settled and not self._settled):
            # a page that just loaded starts on its best download, not on "Back"
            same = next((k for k, it in enumerate(items) if it.kind == "primary"), self._first(items))
        self._settled = settled
        self.focus = same

    def _install_base(self) -> None:
        g = self.game
        b = self.w.bridge

        def done(r: dict) -> None:
            if r.get("opened") == "store" and r.get("url"):
                from ezgd.ui.dialogs.misc import open_url
                open_url(r["url"])
            self.w.toasts.show("Install it in Steam", f"Press “Install” for {r.get('name')} in Steam — then download "
                                                      "the fix here.", "info")
            self.w.in_front.step_away("steam")
        b.call(b.core.install_steam_base(g.id), done, lambda e: self.w.actions.fail("Steam", e), owner=self.w)

    def _toggle_wish(self) -> None:
        g = self.game
        b = self.w.bridge

        def done(on: bool) -> None:
            self.wishlisted = on
            self.w.toasts.show("Added to your wishlist" if on else "Removed from your wishlist", g.title,
                               "success" if on else "info")
            self._build()
            self.w.update()
        b.call(b.core.wishlist_toggle(g.id), done, lambda e: self.w.actions.fail("Wishlist", e), owner=self.w)

    # ------------------------------------------------------------- input
    def command(self, name: str) -> str | None:
        if name in ("lt", "rt") and len(self.games) > 1:      # triggers: the other sites' pages
            self.switch_source(1 if name == "rt" else -1)
            return None
        r = self._list_command(self.items, "focus", name)
        if r == "back":
            self.w.pop_page()
            return None
        return r

    def hit(self, idx: int, click: bool) -> None:
        if 0 <= idx < len(self.items) and self.items[idx].focusable:
            self.focus = idx
            if click and self.items[idx].action:
                self.items[idx].action()

    def hints(self) -> list[tuple[str, str]]:
        h = [("a", "Select")]
        if len(self.games) > 1:
            h += [("lt", ""), ("rt", "Other sites")]
        h.append(("b", "Back"))
        return h

    # ------------------------------------------------------------- paint
    def _notes(self, g) -> list[tuple[str, str]]:
        notes = []
        if self.update_info:
            u = self.update_info
            ver = f" from {u.get('installed')} to {u.get('latest')}" if u.get("installed") and u.get("latest") else ""
            notes.append((theme.CURRENT.success, f"Updating your game{ver}: the download goes over the installed "
                                                 "game. Your saves are backed up first."))
        if g.withdrawn:
            notes.append((theme.CURRENT.danger, f"{theme.source_name(g.source)} has closed this guide, so it is not "
                                                "offered for download."))
        if g.extra.get("warning"):
            notes.append((theme.CURRENT.warning, g.extra["warning"]))
        pw = g.extra.get("archive_password") or theme.source_password(g.source)
        if pw and not self.loading:
            notes.append((theme.CURRENT.warning, f"🔒 Archive password: {pw} — the app enters it for you."))
        if g.extra.get("installer"):
            notes.append((theme.CURRENT.accent, "A repack: after downloading, “Install game” runs its installer."))
        return notes

    def paint(self, p: QPainter) -> None:
        w = self.w
        g = self.game
        s, W, H = self.s, w.width(), w.height()
        if g is None:
            return
        left = 72 * s
        top = 96 * s + 20 * s
        bottom = H - 76 * s - 20 * s
        col_w = W * 0.46 - left
        # left column: what the game is — the same until the page loads, so it is drawn once and then copied
        source = ("UPDATE  ·  " if self.update_info else "") + theme.source_name(g.source).upper()
        facts = [x for x in (g.version and f"Version {g.version}", g.size_text, english.date(g.release_date),
                             ", ".join(g.genres[:3])) if x]
        if g.dedup_key in w.actions.installed_keys:
            facts.insert(0, "In your library")
        if g.size_bytes:
            from ezgd.core.fsutil import install_estimate
            est = install_estimate(g, g.size_bytes)
            if est["install_size"]:
                facts.append(f"needs {'~' if est['install_size_guessed'] else ''}"
                             f"{format_bytes(g.size_bytes + est['install_size'])} free")
        notes = self._notes(g)
        if self.linux is not None:
            from ezgd.ui.ratings import LEVEL_COLORS
            notes.insert(0, (LEVEL_COLORS[self.linux["level"]], self.linux["text"] + "."))
        desc = " ".join((english.description(g) or self.text or "").split()) if not self.loading else ""
        key = ("gameinfo", W, H, round(s, 3), theme.CURRENT.accent, source, g.title, "  ·  ".join(facts),
               tuple(notes), hash(desc))
        w.frames.blit(p, left, top, key, col_w, bottom - top,
                      lambda q: self._paint_info(q, g.title, source, facts, notes, desc, col_w, bottom - top))
        # right column: what you can do
        rx = W * 0.52
        rect = QRectF(rx, top + 10 * s, W - rx - 90 * s, bottom - top - 10 * s)
        p.setFont(w._font(17 * s, 800))
        p.setPen(QColor(255, 255, 255, 190))
        head = "LOADING THE GAME PAGE…" if self.loading else "DOWNLOAD" if not self.error else "COULD NOT LOAD THE PAGE"
        if not self.loading and not self.error and not (g.download_methods or []) and not g.withdrawn:
            head = "NO DOWNLOAD LINKS ON THIS PAGE"
        p.drawText(QRectF(rx, top + 10 * s, rect.width(), 28 * s), Qt.AlignLeft | Qt.AlignVCenter, head)
        rect.setTop(top + 52 * s)
        self._list(p, self.items, self.focus, rect, "_ls", focused=w.zone == "main" and w.overlay is None
                   and w.keyboard is None)
        if self.loading:
            t = time.monotonic()
            for k in range(3):
                a = 0.35 + 0.65 * max(0.0, math.sin(t * 5 - k * 0.7))
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, int(255 * a)))
                p.drawEllipse(QPointF(rx + 14 * s + k * 34 * s, rect.top() + (len(self.items) * 72 + 40) * s),
                              9 * s, 9 * s)
            p.setBrush(Qt.NoBrush)
            w.frames.update_area(QRectF(rx, rect.top() + (len(self.items) * 72 + 25) * s, 120 * s, 30 * s), 60)

    def _paint_info(self, p: QPainter, title: str, source: str, facts: list[str], notes: list[tuple[str, str]],
                    desc: str, col_w: float, height: float) -> None:
        """The left column at (0, 0): source, title, facts, notes and as much of the description as fits."""
        w, s = self.w, self.s
        y = 10 * s
        p.setFont(w._font(15 * s, 800))
        p.setPen(QColor(theme.CURRENT.accent).lighter(130))
        p.drawText(QRectF(0, y, col_w, 24 * s), Qt.AlignLeft | Qt.AlignVCenter, source)
        y += 32 * s
        p.setFont(w._font(min(60 * s, w.width() * 0.04), 900))
        p.setPen(QColor("white"))
        tr = QRectF(0, y, col_w, 170 * s)
        bound = p.boundingRect(tr, Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap, title)
        p.drawText(tr, Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap, title)
        y += min(bound.height(), tr.height()) + 16 * s
        p.setFont(w._font(19 * s, 600))
        p.setPen(QColor(255, 255, 255, 205))
        fr = QRectF(0, y, col_w, 60 * s)
        fb = p.boundingRect(fr, Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap, "  ·  ".join(facts))
        p.drawText(fr, Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap, "  ·  ".join(facts))
        y += min(fb.height(), fr.height()) + 22 * s
        for color, text in notes:
            p.setFont(w._font(17 * s, 600))
            nr = QRectF(18 * s, y, col_w - 18 * s, 200 * s)
            nb = p.boundingRect(nr, Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap, text)
            if y + nb.height() > height:
                break
            p.fillRect(QRectF(0, y + 2 * s, 5 * s, nb.height() - 4 * s), QColor(color))
            p.setPen(QColor(255, 255, 255, 225))
            p.drawText(nr, Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap, text)
            y += nb.height() + 14 * s
        if desc:
            font = w._font(18 * s, 500)
            p.setFont(font)
            p.setPen(QColor(255, 255, 255, 185))
            dr = QRectF(0, y + 6 * s, col_w, max(0.0, height - y - 6 * s))
            lines = int(dr.height() // QFontMetrics(font).lineSpacing())
            if lines > 0:
                p.drawText(dr, Qt.AlignLeft | Qt.AlignTop, "\n".join(wrap_lines(desc, font, dr.width(), lines)))
