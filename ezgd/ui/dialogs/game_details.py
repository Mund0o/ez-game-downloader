"""A game's window: one Download button that takes the best link there is. The other links and the small print are
folded away below it. A site that needs a click opens in here too, below the sites one can always go back to."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QButtonGroup, QDialog, QFrame, QHBoxLayout, QMenu, QScrollArea, QStackedWidget,
                               QVBoxLayout, QWidget)

from ezgd.catalog import english
from ezgd.catalog.models import Game, GameGroup
from ezgd.core.fsutil import format_bytes
from ezgd.downloads.ways import Way, ways
from ezgd.sources.hosts import browser_url, refresh_method
from ezgd.ui import theme
from ezgd.ui.dialogs import browser
from ezgd.ui.dialogs.misc import open_url
from ezgd.ui.icons import icon
from ezgd.ui.widgets.common import Banner, button, chip, clear_layout, label, tool
from ezgd.ui.widgets.download_ways import Fold, WaysBox
from ezgd.ui.widgets.game_facts import FactsTable, facts, free_room, room, short_text, summary, usual_folder
from ezgd.ui.widgets.game_overview import home_path
from ezgd.ui.widgets.picture import GamePicture
from ezgd.ui.widgets.source_pill import SourcePill


class GameDetailsDialog(QDialog):
    def __init__(self, actions, group: GameGroup, parent=None, update: dict | None = None):
        super().__init__(parent)
        self.update_info = update            # opened from the Library's "Update": the download goes over the game
        self.actions = actions
        self.bridge = actions.bridge
        self.entries: list[Game] = list(group.entries)
        self.current: Game | None = None
        self.setWindowTitle(group.title)
        self.resize(940, 540)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.top = QWidget()
        self.top.setObjectName("plain")
        top = QHBoxLayout(self.top)
        top.setContentsMargins(20, 14, 16, 2)
        self.back_btn = button("Pick another site", "back", on_click=self.leave_browser)
        self.back_btn.setAutoDefault(False)
        self.back_btn.hide()
        top.addWidget(self.back_btn)
        self.tabs_box = QHBoxLayout()
        self.tabs_box.setSpacing(6)
        top.addLayout(self.tabs_box)
        top.addStretch(1)
        self.more_btn = tool("more", "More", self._more_menu)
        self.more_btn.setAccessibleName("More")
        top.addWidget(self.more_btn)
        outer.addWidget(self.top)
        self.tab_group = QButtonGroup(self)
        self.tab_group.setExclusive(True)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.body = QWidget()
        self.body_lay = QVBoxLayout(self.body)
        self.body_lay.setContentsMargins(20, 10, 20, 18)
        self.body_lay.setSpacing(12)
        self.scroll.setWidget(self.body)
        self.pages = QStackedWidget()            # the game, or the site it is downloaded from
        self.pages.addWidget(self.scroll)
        outer.addWidget(self.pages, 1)
        self.web = None                          # the in-app browser while it is shown
        self._linux_info: dict = {}
        self.ways_box: WaysBox | None = None
        self.folds: list[Fold] = []

        self._build_tabs()
        self.load(group.primary)
        # duplicates offered by other sources that are already in the local catalog
        self.bridge.call(self.bridge.core.related(group.primary.id), self._add_related, owner=self)

    # ---------------------------------------------------------------- tabs
    def _build_tabs(self) -> None:
        clear_layout(self.tabs_box)
        for b in self.tab_group.buttons():
            self.tab_group.removeButton(b)
        for g in self.entries:
            same = [x for x in self.entries if x.source == g.source]       # (a site can have two versions of a game)
            b = SourcePill(g.source, theme.source_name(g.source) + (f" {same.index(g) + 1}" if len(same) > 1 else ""), True)
            b.setToolTip(" ".join(x for x in (g.title, g.version) if x))
            b.setChecked(self.current is None or g.id == self.current.id)
            b.clicked.connect(lambda _=False, g=g: self._pick(g))
            self.tab_group.addButton(b)
            self.tabs_box.addWidget(b)

    def _pick(self, g: Game) -> None:
        """A site's button: back from the browser if that is open, and to that site's links."""
        self.leave_browser()
        if self.current is None or g.id != self.current.id:
            self.load(g)

    # ---------------------------------------------------------------- the site itself
    def show_browser(self, web) -> None:
        """The in-app browser, in this window (see browser.open_browser_download)."""
        self.leave_browser()
        self.web = web
        # (isHidden: hidden itself, not just out of sight because this window was minimised)
        web.went_away.connect(lambda: self.web is web and web.isHidden()
                              and QTimer.singleShot(0, self, lambda: self._browser_left(web)))
        self.pages.addWidget(web)
        self.back_btn.setText("Pick another site" if len(self.entries) > 1 else "Back to the game")
        self.back_btn.show()
        self.more_btn.hide()
        over = self.parentWidget().window() if self.parentWidget() is not None else None
        most = max(540, over.height() - 40) if over is not None else 860
        self.resize(max(self.width(), 1100), max(self.height(), min(860, most)))
        self.pages.setCurrentWidget(web)
        web.view.setFocus()

    def leave_browser(self) -> None:
        if self.web is not None:
            web = self.web
            web.close()                          # (its downloads go on: then it is only hidden)
            self._browser_left(web)

    def _browser_left(self, web) -> None:
        """Closed, or done: its download is on its way."""
        if self.web is not web:
            return
        self.web = None
        self.pages.setCurrentWidget(self.scroll)
        self.pages.removeWidget(web)
        self.back_btn.hide()
        self.more_btn.show()
        if web.all_started:
            self.download_started()

    def done(self, result: int) -> None:
        web, self.web = self.web, None
        if web is not None:
            web.close()
        super().done(result)

    def _add_related(self, related: list[Game]) -> None:
        known = {g.id for g in self.entries}
        new = [g for g in related if g.id not in known]
        if new:
            self.entries += new
            self._build_tabs()

    # ---------------------------------------------------------------- load
    def load(self, game: Game | None, force: bool = False) -> None:
        if game is None:
            return
        self.current = game
        for b, g in zip(self.tab_group.buttons(), self.entries):
            b.setChecked(g.id == game.id)
        self._clear()
        self._render_header(game, None)
        self.body_lay.addStretch(1)
        self.bridge.call(self.bridge.core.details(game.id, force), self._loaded, self._failed, owner=self)

    def _clear(self) -> None:
        clear_layout(self.body_lay)
        self.ways_box, self.folds, self.banner_box = None, [], None

    def _loaded(self, game: Game) -> None:
        if self.current is None or game.id != self.current.id:
            return
        self.current = game
        idx = next((i for i, g in enumerate(self.entries) if g.id == game.id), None)
        if idx is not None:
            self.entries[idx] = game
        self._clear()
        for m in game.download_methods or []:
            refresh_method(m)
        found = [] if game.withdrawn else ways(game.download_methods)
        self._render_header(game, found)
        self._render_notes(game, found)
        if not game.withdrawn:
            self._render_more(game, found)
        self.body_lay.addStretch(1)
        self._fit()

    def _fit(self) -> None:
        """As tall as what it shows, as far as there is room; never smaller again (that would jump about)."""
        self.body_lay.activate()
        width = self.scroll.viewport().width()
        want = self.top.sizeHint().height() + max(self.body_lay.totalHeightForWidth(width), 0) + 4
        over = self.parentWidget().window() if self.parentWidget() is not None else None
        most = max(540, over.height() - 60) if over is not None else 820
        if min(want, most) > self.height():
            self.resize(self.width(), min(want, most))

    def download_started(self, *_snap) -> None:
        """The download is on its way (Downloads shows it): nothing left to do on this page."""
        try:
            if self.isVisible():
                self.accept()
        except RuntimeError:          # already gone
            pass

    def _needs_browser(self, g: Game, index: int, reason: str, url: str) -> bool:
        """The link turned out to work only in a browser: straight on in the in-app one, no question in between."""
        try:
            if not self.isVisible():
                return False
        except RuntimeError:
            return False
        self.load(self.current)                  # the link is now shown as browser-only
        if not browser.AVAILABLE:
            return False
        m = g.download_methods[index]
        browser.open_browser_download(self.actions, g, url or browser_url(m, g.url), m.label, self,
                                      method_url=m.url)
        self.actions.toasts.show("This one needs a click on the site", reason, "info")
        return True

    def _password(self, g: Game) -> str | None:
        return g.extra.get("archive_password") or theme.source_password(g.source)

    def _download_in_app(self, g: Game, m, target: str) -> None:
        browser.open_browser_download(self.actions, g, target, m.label, self, method_url=m.url)
        if target != m.url:
            self.actions.toasts.show(f"Click “{m.label}” on the page",
                                     f"{m.label} only accepts visits that come from {theme.source_name(g.source)}'s "
                                     "game page.", "info")

    def _open_via(self, g: Game, m, target: str) -> None:
        self._open_page(g, target)
        if target != m.url:
            self.actions.toasts.show(f"Click “{m.label}” on the page",
                                     f"{m.label} only accepts visits that come from {theme.source_name(g.source)}'s "
                                     "game page.", "info")

    def _open_page(self, g: Game, url: str) -> None:
        open_url(url)
        pw = self._password(g)
        if pw:
            self.actions.toasts.show(f"🔒 Archive password: {pw}",
                                     f"Every {theme.source_name(g.source)} archive needs it when you unpack it.",
                                     "warning")

    def _failed(self, err: BaseException) -> None:
        try:
            self.go.setText("No links")
            self.caption.setText("")
        except RuntimeError:          # replaced by a newer load
            return
        b = Banner("error", f"Could not load the game page: {err}")
        b.add_action("Retry", lambda: self.load(self.current, True), "retry")
        b.add_action("Report", lambda: self.actions.report(self, self.current.source, self.current.url, str(err)),
                     "bug")
        self.body_lay.insertWidget(1, b)

    # -------------------------------------------------------------- render
    def _render_header(self, g: Game, found: list[Way] | None) -> None:
        """The picture, the name and the one button. ``found`` None: the page is still being read."""
        hero = QFrame()
        hero.setObjectName("hero")
        row = QHBoxLayout(hero)
        row.setContentsMargins(16, 16, 20, 16)
        row.setSpacing(22)
        cover = GamePicture(self.actions.covers, 384, 216)
        cover.set_game(g.title, g.cover_url)
        row.addWidget(cover, 0, Qt.AlignVCenter)
        col = QVBoxLayout()
        col.setSpacing(0)
        col.addStretch(1)
        self.chips = QHBoxLayout()
        self.chips.setSpacing(6)
        if g.dedup_key in self.actions.installed_keys:
            self.chips.addWidget(chip("In library", theme.CURRENT.success))
        for genre in g.genres[:3]:
            self.chips.addWidget(chip(genre, theme.CURRENT.muted))
        self.chips.addStretch(1)
        col.addLayout(self.chips)
        col.addSpacing(8)
        col.addWidget(label(g.title, "title", wrap=True))
        col.addSpacing(3)
        about = label(summary(g), "muted", wrap=True)
        about.setHidden(not about.text())
        col.addWidget(about)
        col.addSpacing(18)

        self.best = found[0] if found else None
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        site = theme.source_name(g.source)
        in_app = self.best is None or self.best.in_app or browser.AVAILABLE
        self.go = button("Getting the links…" if found is None else f"Download from {site}" if in_app else f"Open on {site}",
                         "download" if in_app else "external", "primary", on_click=lambda: self._start(self.best, False))
        self.go.setMinimumHeight(44)
        self.go.setEnabled(self.best is not None)
        self.go.setDefault(True)
        self.go.setHidden(found is not None and self.best is None)
        buttons.addWidget(self.go)
        self.options = tool("folder", "Choose the folder and files first", lambda: self._start(self.best, True))
        self.options.setAccessibleName("Download options")
        self.options.setVisible(self.best is not None and self.best.in_app)
        buttons.addWidget(self.options)
        self._wish_btn = tool("heart", "", lambda: self._toggle_wishlist(g))
        self._wish_state(False)
        self.bridge.call(self.bridge.core.wishlist_item_for(g.id), lambda it: self._wish_state(it is not None),
                         lambda _e: None, owner=self)
        buttons.addWidget(self._wish_btn)
        buttons.addStretch(1)
        col.addLayout(buttons)
        col.addSpacing(8)
        self.caption = label(self._caption(g), "small", wrap=True)
        col.addWidget(self.caption)
        col.addStretch(1)
        row.addLayout(col, 1)
        self.body_lay.addWidget(hero)
        self._ask_linux(g)

    def _caption(self, g: Game) -> str:
        """What the button is going to do."""
        w = self.best
        if w is None:
            return ""
        if w.in_app:
            how = f"{len(w.indices)} parts from {w.name}" if w.kind == "parts" else w.name
            where = home_path(usual_folder(self.actions.settings))
            size = f", {format_bytes(w.size)}" if w.size and not g.size_bytes else ""
            return how + size + (f". Goes into {where}" if where else "")
        m = g.download_methods[w.indices[0]]
        site = theme.source_name(g.source) if browser_url(m, g.url) != m.url or m.url == g.url else w.name
        part = f" for part 1 of {len(w.indices)}" if w.kind == "browser_parts" else ""
        there = f"click “{w.name}” there" if site != w.name and w.name != "Download in your browser" \
            else "click the download button there"
        return f"Opens {site}{part}" + (" here in the app" if browser.AVAILABLE else "") + f": {there}."

    def _render_notes(self, g: Game, found: list[Way]) -> None:
        """Only what changes what you do now."""
        def add(kind: str, text: str) -> Banner:
            b = Banner(kind, text)
            self.body_lay.addWidget(b)
            return b
        if g.withdrawn:
            notice = g.extra.get("closed_notice") or "The guide is closed."
            add("error", f"{theme.source_name(g.source)} has closed this guide, so the app does not offer it for "
                         f"download and has removed it from your lists. The site says: “{notice}”")
            return
        if self.update_info:
            u = self.update_info
            ver = f" from {u['installed']} to {u['latest']}" if u.get("installed") and u.get("latest") else ""
            add("success", f"Updating {u.get('title') or g.title}{ver}. It goes over your installed game"
                           + (f" in {home_path(u['dest'])}" if u.get("dest") else "") + ". Your saves are backed up "
                           "first; settings and fixes stay.")
        free = free_room(self.actions.settings)
        needs, too_much = room(g, free)
        if too_much:
            b = add("warning", f"Not enough space: it needs {needs}, and you have {format_bytes(free)} free.")
            if self.best is not None and self.best.in_app:
                b.add_action("Choose another folder…", lambda: self._start(self.best, True), "folder")
        if g.extra.get("warning"):
            add("warning", g.extra["warning"])
        if not found:
            add("warning", "No download links were found on this game page. The page may require signing in on the "
                           "website, or its layout changed.").add_action(
                f"Open on {theme.source_name(g.source)}", lambda: self._open_page(g, g.url), "external")
        if g.extra.get("steam_base_game"):
            self._steam_base_holder = QVBoxLayout()
            self.body_lay.addLayout(self._steam_base_holder)
            self.bridge.call(self.bridge.core.steam_base_info(g.id),
                             lambda info, gid=g.id: self._steam_base(gid, info), owner=self)

    def _render_more(self, g: Game, found: list[Way]) -> None:
        """What is there for who wants it: the text, the facts, the other links."""
        text = english.description(g)
        self._text = text if text is not None else "Putting the text into English…"
        if text is None:
            self.bridge.call(self.bridge.core.english.description(g.id), lambda t: self._show_text(g, t),
                             lambda _e: self._show_text(g, None), owner=self)
        more = QWidget()
        more.setObjectName("plain")
        lay = QVBoxLayout(more)
        lay.setContentsMargins(0, 0, 0, 6)
        lay.setSpacing(12)
        notes = []
        if g.extra.get("emulated"):
            notes.append(f"This is the {g.extra['emulated']} version of the game. It comes with a console emulator to "
                         "play it.")
        if g.extra.get("installer"):
            from ezgd.sources.fitgirl import INSTALL_NOTE
            notes.append(INSTALL_NOTE)
        for n in notes:
            lay.addWidget(label(n, "muted", wrap=True))
        lay.addWidget(FactsTable(facts(g, free_room(self.actions.settings), self._password(g))))
        self.about = label(short_text(self._text), wrap=True, selectable=True)
        self.about.setHidden(not self._text)
        self._fold("About this game", more, self.about)
        self.folds[-1].toggled.connect(lambda on: self.about.setText(self._text if on else short_text(self._text)))
        tips = {}
        for i, m in enumerate(g.download_methods or []):
            tips[i] = "\n".join(x for x in (m.file_name, m.note, "The site itself warns about deceptive ads there."
                                            if m.flagged_dangerous else "") if x)
        box = WaysBox(found, tips, self.best, browser.AVAILABLE)
        if box.empty:
            box.deleteLater()
            return
        self.ways_box = box
        box.chosen.connect(self._start)
        box.part.connect(self._open_link)
        box.imported.connect(lambda: self.actions.import_downloaded(self, g))
        self._fold("Other ways to download", box)

    def _show_text(self, g: Game, text: str | None) -> None:
        """The text came in English — or did not (``None``): then it is shown as the site has it."""
        if self.current is None or self.current.id != g.id or not self.folds:
            return
        self._text = text or g.description
        try:
            self.about.setText(self._text if self.folds[0].isChecked() else short_text(self._text))
        except RuntimeError:                  # the page was drawn anew
            return
        QTimer.singleShot(0, self, self._fit)

    def _fold(self, text: str, box: QWidget, always: QWidget | None = None) -> None:
        """``always``: stands between the line and the box, open or not."""
        f = Fold(text, box)
        f.toggled.connect(lambda _on: QTimer.singleShot(0, f, self._fit))      # (once it is laid out)
        self.folds.append(f)
        self.body_lay.addWidget(f, 0, Qt.AlignLeft)
        if always is not None:
            self.body_lay.addWidget(always)
        self.body_lay.addWidget(box)

    def unfold(self) -> None:
        for f in self.folds:
            f.setChecked(True)

    # ------------------------------------------------------------- download
    def _start(self, w: Way | None, ask: bool) -> None:
        g = self.current
        if w is None or g is None:
            return
        if not w.in_app:
            self._open_link(w.indices[0], not browser.AVAILABLE)
            return
        go, options, box = self.go, self.options, self.ways_box

        def enable(on: bool) -> None:
            """Off until it is over, so a second click does not start the same download twice."""
            try:
                go.setEnabled(on)
                options.setEnabled(on)
                if box is not None:
                    box.set_enabled(on)
            except RuntimeError:          # the page was drawn anew in the meantime
                pass
        enable(False)
        if w.kind == "parts":
            self.actions.start_download_set(self, g.id, list(w.indices), f"{g.title} ({w.name})", self.download_started,
                                            ask=ask, total=w.size, on_stop=lambda: enable(True))
        else:
            i = w.indices[0]
            self.actions.start_download(self, g.id, i, self.download_started, ask=ask, on_stop=lambda: enable(True),
                                        on_manual=lambda why, url: self._needs_browser(g, i, why, url))

    def _open_link(self, index: int, outside: bool) -> None:
        """A link that needs the site itself: in the app's browser, or (``outside``) in the user's own."""
        g = self.current
        m = g.download_methods[index]
        target = browser_url(m, g.url)
        (self._open_via if outside else self._download_in_app)(g, m, target)

    def _more_menu(self) -> None:
        g, m = self.current, QMenu(self)
        m.addAction(f"Open on {theme.source_name(g.source)}", lambda: self._open_page(g, g.url))
        if self.best is not None:
            url = g.download_methods[self.best.indices[0]].url
            m.addAction("Copy download link", lambda: QGuiApplication.clipboard().setText(url))
        pw = self._password(g)
        if pw:
            m.addAction("Copy archive password", lambda: QGuiApplication.clipboard().setText(pw))
        m.addAction("Import downloaded file…", lambda: self.actions.import_downloaded(self, g))
        m.addSeparator()
        m.addAction("Read the page again", lambda: self.load(self.current, True))
        m.addAction("Report a problem…", lambda: self.actions.report(self, g.source, g.url, ""))
        m.exec(self.more_btn.mapToGlobal(self.more_btn.rect().bottomLeft()))

    # ------------------------------------------------------------- linux, wishlist
    def _ask_linux(self, g: Game) -> None:
        """How well it runs under Proton: the players' reports (offline index) and ProtonDB's own tier."""
        self._linux_info = {}
        self._linux = None
        self.bridge.call(self.bridge.core.linux_ratings([(g.steam_app_id, g.title)]),
                         lambda r: self._show_linux(g.id, rating=r[0] if r else None), lambda _e: None, owner=self)
        if g.steam_app_id:
            self.bridge.call(self.bridge.core.protondb_summary(g.steam_app_id),
                             lambda t: self._show_linux(g.id, tier=t), lambda _e: None, owner=self)

    def _show_linux(self, game_id: str, rating: dict | None = None, tier: dict | None = None) -> None:
        from ezgd.ui.ratings import LEVEL_COLORS
        if self.current is None or self.current.id != game_id:
            return
        if rating is not None:
            self._linux_info["rating"] = rating
        if tier and tier.get("tier"):
            self._linux_info["tier"] = tier
        r, t = self._linux_info.get("rating"), self._linux_info.get("tier")
        if not r:
            return
        try:
            if self._linux is None:
                self._linux = chip(r["label"], LEVEL_COLORS[r["level"]])
                self.chips.insertWidget(0, self._linux)
            self._linux.setToolTip(r["text"] + (f"\nProtonDB: {str(t['tier']).capitalize()}"
                                                + (f" ({t['total']} reports)" if t.get("total") else "") if t else ""))
        except RuntimeError:
            pass

    def _wish_state(self, on: bool) -> None:
        text = "On your wishlist: press to take it off" if on else \
            "Put it on your wishlist: the app tells you when there is a newer version"
        try:
            self._wish_btn.setToolTip(text)
            self._wish_btn.setAccessibleName("On your wishlist" if on else "Wishlist")
            self._wish_btn.setIcon(icon("heart-filled" if on else "heart",
                                        theme.CURRENT.danger if on else theme.CURRENT.text))
        except RuntimeError:
            pass

    def _toggle_wishlist(self, g: Game) -> None:
        def done(on: bool) -> None:
            self._wish_state(on)
            self.actions.toasts.show("Added to your wishlist" if on else "Removed from your wishlist", g.title,
                                     "success" if on else "info")
        self.bridge.call(self.bridge.core.wishlist_toggle(g.id), done, lambda e: self.actions.fail("Wishlist", e),
                         owner=self)

    def _steam_base(self, game_id: str, info: dict | None) -> None:
        """Fix-only pages: the game itself is free on Steam; the fix goes into its folder."""
        if not info or self.current is None or self.current.id != game_id:
            return
        try:
            holder = self._steam_base_holder
        except (AttributeError, RuntimeError):
            return
        if info["installed"]:
            b = Banner("success", f"Only the fix is offered here — the game is “{info['name']}” on Steam, and it is "
                                  f"installed ({info['folder']}). Download the fix: the app puts it into that folder "
                                  "(the files it replaces are backed up).")
        else:
            b = Banner("info", f"Only the fix is offered here: the game itself is “{info['name']}”, free on Steam. "
                               "1. Install it in Steam. 2. Download the fix below — when it finishes, the app puts it "
                               "into the Steam game's folder (the files it replaces are backed up). Then press Play "
                               "here, with Steam running.")

            def install() -> None:
                def done(r: dict) -> None:
                    if r.get("opened") == "store" and r.get("url"):
                        open_url(r["url"])
                    self.actions.toasts.show("Install it in Steam", f"Press “Install Game” for {r['name']} in Steam, "
                                             "then download the fix here.", "info")
                self.bridge.call(self.bridge.core.install_steam_base(game_id), done,
                                 lambda e: self.actions.fail("Steam", e))
            b.add_action("Install in Steam", install, "steam")
        try:
            holder.addWidget(b)
        except RuntimeError:
            pass
