"""Wishlist: games you want, found on Steam's store and tracked on every source until one offers them."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QButtonGroup, QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QSizePolicy,
                               QVBoxLayout, QWidget)

from ezgd.catalog.models import GameGroup
from ezgd.ui import theme
from ezgd.ui.dialogs.misc import open_url
from ezgd.ui.icons import icon
from ezgd.ui.widgets.common import FlowLayout, button, chip, clear_layout, label, relative_time, source_chip
from ezgd.ui.widgets.page_head import GAP, SIDE, PageHead, SearchBox
from ezgd.ui.widgets.picture import GamePicture
from ezgd.ui.widgets.popular import PopularGames

STATUS = {
    "available": ("Available", "success"),
    "library": ("In your library", "info"),
    "closed": ("Guide closed", "warning"),
    "waiting": ("Not available yet", "muted"),
}
FILTERS = [("all", "All"), ("available", "Available"), ("waiting", "Waiting"), ("library", "In library")]
COVER_W, COVER_H = 104, 156


class WishlistPage(QWidget):
    available_changed = Signal(int)            # games a site has now (the sidebar's badge)
    def __init__(self, actions, parent=None):
        super().__init__(parent)
        self.actions = actions
        self.bridge = actions.bridge
        self.items: list[dict] = []
        self.kind = "all"

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        # add a game: Steam's store knows every game, even ones no site has yet
        head = PageHead("Wishlist")
        self.search = head.add(SearchBox("Add a game, like Hollow Knight Silksong"), 1)
        self.search.setToolTip("Looks in Steam's store: every game has one Steam ID, whatever the download sites call it, "
                               "so the app recognises it on every site.")
        self.search.returnPressed.connect(self._search_now)
        self.search.textChanged.connect(lambda _t: self._debounce.start())
        outer.addWidget(head)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        self.lay = QVBoxLayout(body)
        self.lay.setContentsMargins(SIDE, 0, SIDE, 18)
        self.lay.setSpacing(GAP)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        self.results_card, rl = self._card()
        self.results_box = QVBoxLayout()
        self.results_box.setSpacing(8)
        rl.addLayout(self.results_box)
        self.results_card.hide()
        self.lay.addWidget(self.results_card)
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(500)
        self._debounce.timeout.connect(self._search_now)
        self._search_gen = 0

        self.bar = QWidget()
        chips = QHBoxLayout(self.bar)
        chips.setContentsMargins(0, 0, 0, 0)
        chips.setSpacing(10)
        self.filter_group = QButtonGroup(self)
        self.filter_group.setExclusive(True)
        self.filter_buttons: dict[str, QPushButton] = {}
        for key, text in FILTERS:
            b = QPushButton(text)
            b.setProperty("variant", "chip")
            b.setCheckable(True)
            b.setChecked(key == "all")
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, k=key: self._set_filter(k))
            self.filter_group.addButton(b)
            self.filter_buttons[key] = b
            chips.addWidget(b)
        chips.addStretch(1)
        self.summary = label("", "small")
        chips.addWidget(self.summary)
        self.check_btn = button("Check now", "refresh", tooltip="Search every site for your wishlist now",
                                on_click=self.check_now)
        chips.addWidget(self.check_btn)
        self.bar.hide()
        self.lay.addWidget(self.bar)

        self.list_box = QVBoxLayout()
        self.list_box.setSpacing(10)
        self.lay.addLayout(self.list_box)
        self.popular = PopularGames(actions)
        self.popular.opened.connect(self._open_group)
        self.lay.addWidget(self.popular)
        self.lay.addStretch(1)

    @staticmethod
    def _card() -> tuple[QFrame, QVBoxLayout]:
        f = QFrame()
        f.setObjectName("card")
        lay = QVBoxLayout(f)
        lay.setContentsMargins(18, 14, 18, 14)
        lay.setSpacing(8)
        return f, lay

    # ----------------------------------------------------------------- data
    def load(self) -> None:
        self.bridge.call(self.bridge.core.wishlist(), self._loaded, owner=self)

    def _loaded(self, items: list[dict]) -> None:
        self.items = items
        n_av = sum(1 for i in items if i["status"] == "available")
        self.available_changed.emit(n_av)
        self.bar.setVisible(bool(items))
        self.summary.setText("Looked for on every site, every few hours")
        for key, b in self.filter_buttons.items():
            n = len(items) if key == "all" else sum(1 for i in items if i["status"] == key or
                                                     (key == "waiting" and i["status"] == "closed"))
            b.setText(f"{dict(FILTERS)[key]} ({n})" if items else dict(FILTERS)[key])
        self._render()

    def _set_filter(self, key: str) -> None:
        self.kind = key
        self._render()

    def _render(self) -> None:
        clear_layout(self.list_box)
        shown = [i for i in self.items if self.kind == "all" or i["status"] == self.kind
                 or (self.kind == "waiting" and i["status"] == "closed")]
        order = {"available": 0, "waiting": 1, "closed": 2, "library": 3}
        shown.sort(key=lambda i: (order.get(i["status"], 9), -(i.get("added_at") or 0)))
        if not self.items:
            self.list_box.addWidget(self._nothing_yet())
            return
        if not shown:
            self.list_box.addWidget(label("Nothing here with this filter.", "muted"))
            return
        for it in shown:
            self.list_box.addWidget(self._row(it))

    def _nothing_yet(self) -> QFrame:
        f, outer = self._card()
        row = QHBoxLayout()
        row.setContentsMargins(2, 4, 0, 4)
        row.setSpacing(16)
        heart = QLabel()
        heart.setPixmap(icon("heart", theme.mix(theme.CURRENT.accent, "#ffffff", 0.68), 20).pixmap(20, 20))
        row.addWidget(heart)
        col = QVBoxLayout()
        col.setSpacing(2)
        name = label("Your wishlist is empty")
        name.setStyleSheet("font-weight: 700; font-size: 11pt;")
        col.addWidget(name)
        col.addWidget(label("Search above, even for a game that isn't out yet. We keep looking on every site and tell you "
                            "when it's there.", "muted", wrap=True))
        row.addLayout(col, 1)
        outer.addLayout(row)
        return f

    def _row(self, it: dict) -> QFrame:
        f, outer = self._card()
        lay = QHBoxLayout()
        lay.setSpacing(16)
        outer.addLayout(lay)
        cover = GamePicture(self.actions.covers, COVER_W, COVER_H)
        cover.set_game(it["title"], it.get("cover_url") or next((m.get("cover_url") for m in it["matches"]
                                                                 if m.get("cover_url")), None))
        lay.addWidget(cover, 0, Qt.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(6)
        t = label(it["title"], "h2", wrap=True)
        col.addWidget(t)
        chips = FlowLayout(spacing=6)
        text, kind = STATUS.get(it["status"], ("Unknown", "muted"))
        color = {"success": theme.CURRENT.success, "info": theme.CURRENT.info, "warning": theme.CURRENT.warning,
                 "muted": theme.CURRENT.muted}[kind]
        chips.addWidget(chip(("● " if it["status"] == "available" else "") + text, color))
        if it.get("coming_soon"):
            chips.addWidget(chip("Coming soon", theme.CURRENT.accent))
        if it.get("release_text") and not it.get("coming_soon"):
            chips.addWidget(chip(it["release_text"], theme.CURRENT.muted))
        elif it.get("release_text") and it["release_text"] != "Coming soon":
            chips.addWidget(chip(it["release_text"], theme.CURRENT.muted))
        col.addLayout(chips)
        live = [m for m in it["matches"] if not m["withdrawn"]]
        closed = [m for m in it["matches"] if m["withdrawn"]]
        if live:
            src = FlowLayout(spacing=6)
            src.addWidget(label("On:", "small"))
            for m in live:
                c = source_chip(m["source"])
                if m.get("version"):
                    c.setText(f"{theme.source_name(m['source'])} · {m['version']}")
                c.setToolTip(m["title"])
                src.addWidget(c)
            col.addLayout(src)
        if it["status"] == "closed" and closed:
            col.addWidget(label(f"{', '.join(sorted({theme.source_name(m['source']) for m in closed}))} closed its "
                                "guide for this game, so it is not offered. The app keeps watching other sources.",
                                "small", wrap=True))
        elif it["status"] == "waiting":
            col.addWidget(label("No source has it yet." + (" It is not released yet." if it.get("coming_soon")
                                                          else "") + " You get a notification when one does.",
                                "small", wrap=True))
        elif it["status"] == "library":
            col.addWidget(label("You already have it — remove it from the wishlist, or keep it to hear about other "
                                "sources.", "small", wrap=True))
        checked = it.get("checked_at")
        col.addWidget(label(f"Last checked {relative_time(checked)}" if checked else "Not checked on the sites yet",
                            "small"))
        col.addStretch(1)
        lay.addLayout(col, 1)
        acts = QVBoxLayout()
        acts.setSpacing(6)
        if live:
            b = button("  Get it", "download", "primary", tooltip="Open the game page with its download options",
                       on_click=lambda it=it: self._open(it))
            b.setMinimumHeight(38)
            acts.addWidget(b)
        if it.get("steam_app_id"):
            from ezgd.catalog.steamstore import store_url
            acts.addWidget(button("Steam page", "external", "ghost",
                                  on_click=lambda u=store_url(it["steam_app_id"]): open_url(u)))
        acts.addWidget(button("Check", "refresh", "ghost", tooltip="Search every source for this game now",
                              on_click=lambda it=it: self._check_one(it)))
        acts.addWidget(button("Remove", "heart-filled", "ghost", tooltip="Remove from the wishlist",
                              on_click=lambda it=it: self._remove(it)))
        acts.addStretch(1)
        lay.addLayout(acts)
        if it["status"] == "available":
            f.setStyleSheet(f"QFrame#card {{ border-color: {theme.CURRENT.success}; }}")
        return f

    # -------------------------------------------------------------- actions
    def _open(self, it: dict) -> None:
        ids = [m["game_id"] for m in it["matches"] if not m["withdrawn"]]

        def got(games) -> None:
            if not games:
                self.actions.toasts.show("Not in the catalog any more", "Press Check to look again.", "warning")
                return
            from ezgd.ui.dialogs.game_details import GameDetailsDialog
            GameDetailsDialog(self.actions, GameGroup(games[0].dedup_key, games), self).exec()
        self.bridge.call(self.bridge.core.games_by_ids(ids), got, owner=self)

    def _open_group(self, group) -> None:
        from ezgd.ui.dialogs.game_details import GameDetailsDialog
        GameDetailsDialog(self.actions, group, self).exec()

    def apply_card_size(self, key: str) -> None:
        self.popular.set_card_size(key)

    def refresh_installed(self) -> None:
        self.popular.set_installed(self.actions.installed_keys)

    def _remove(self, it: dict) -> None:
        self.bridge.call(self.bridge.core.wishlist_remove(it["id"]),
                         lambda _r: (self.actions.toasts.show("Removed from your wishlist", it["title"]), self.load()),
                         lambda e: self.actions.fail("Wishlist", e), owner=self)

    def _check_one(self, it: dict) -> None:
        self.actions.toasts.show("Checking…", f"Looking for {it['title']} on every source.")
        self.bridge.call(self.bridge.core.wishlist_check(it["id"], True), lambda _r: self.load(),
                         lambda e: self.actions.fail("Wishlist", e), owner=self)

    def check_now(self) -> None:
        if not self.items:
            return
        self.check_btn.setEnabled(False)
        self.check_btn.setText("Checking…")

        def done(res) -> None:
            self.check_btn.setEnabled(True)
            self.check_btn.setText("Check now")
            n = sum(1 for r in res if r["status"] == "available")
            self.actions.toasts.show("Wishlist checked", f"{n} of {len(res)} game(s) can be downloaded now.",
                                     "success" if n else "info")
            self.load()

        def failed(e) -> None:
            self.check_btn.setEnabled(True)
            self.check_btn.setText("Check now")
            self.actions.fail("Wishlist", e)
        self.bridge.call(self.bridge.core.wishlist_check(None, True), done, failed, owner=self)

    # --------------------------------------------------------------- search
    def _search_now(self) -> None:
        term = self.search.text().strip()
        self._search_gen += 1
        gen = self._search_gen
        clear_layout(self.results_box)
        self.results_card.setVisible(len(term) >= 2)
        if len(term) < 2:
            return
        self.results_box.addWidget(label("Searching Steam…", "small"))
        self.bridge.call(self.bridge.core.steam_search(term),
                         lambda res: gen == self._search_gen and self._results(res),
                         lambda e: gen == self._search_gen and self._search_failed(e), owner=self)

    def _search_failed(self, err) -> None:
        clear_layout(self.results_box)
        self.results_box.addWidget(label(f"Steam's search did not answer ({err}). You can still add the game by "
                                         "name:", "small", wrap=True))
        self.results_box.addWidget(button(f"Add “{self.search.text().strip()}”", "heart", on_click=lambda: self._add(
            None, self.search.text().strip())), 0, Qt.AlignLeft)

    def _results(self, res: list[dict]) -> None:
        clear_layout(self.results_box)
        if not res:
            self.results_box.addWidget(label("Steam knows no game by that name. Add it by name anyway:", "small"))
            self.results_box.addWidget(button(f"Add “{self.search.text().strip()}”", "heart",
                                              on_click=lambda: self._add(None, self.search.text().strip())),
                                       0, Qt.AlignLeft)
            return
        for r in res[:8]:
            row = QHBoxLayout()
            row.setSpacing(10)
            img = GamePicture(self.actions.covers, 92, 34, 6)
            img.set_game(r["name"], r.get("image"))
            row.addWidget(img)
            name = label(r["name"])
            name.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            name.setStyleSheet("font-weight: 600;")
            row.addWidget(name, 1)
            if r.get("price") is not None:
                row.addWidget(label(f"{r['price']:.2f} {r.get('currency') or ''}".strip(), "small"))
            if r.get("wishlisted"):
                row.addWidget(chip("On your wishlist", theme.CURRENT.success))
            else:
                row.addWidget(button("Add", "heart", "primary",
                                     on_click=lambda r=r: self._add(r["appid"], r["name"])))
            self.results_box.addLayout(row)

    def _add(self, appid: int | None, name: str) -> None:
        if not name:
            return

        def done(it: dict) -> None:
            self.actions.toasts.show("Added to your wishlist", f"{it['title']} — the app now looks for it on every "
                                                               "source.", "success")
            self.search.clear()
            clear_layout(self.results_box)
            self.results_card.hide()
            self.load()
        self.bridge.call(self.bridge.core.wishlist_add(appid, name), done, lambda e: self.actions.fail("Wishlist", e),
                         owner=self)
