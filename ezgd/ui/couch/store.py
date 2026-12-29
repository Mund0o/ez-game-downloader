"""The Store tab: shelves, filters and the search over every site."""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPainterPath, QPen

from ezgd.ui import theme
from ezgd.ui.couch.keyboard import Keyboard
from ezgd.ui.couch.page import Page
from ezgd.ui.couch.text import source_tags
SORT_NAMES = {"relevance": "Best match", "recent": "Newest", "title": "A – Z", "sources": "Most sites"}


class SeeAll:
    """The last tile of a Discover shelf: opens that shelf as a full, scrolling grid."""

    def __init__(self, filter_key: str, title: str, count: int):
        self.filter_key, self.title, self.count = filter_key, title, count
        self.key = f"seeall:{filter_key}"
        self.entries: list = []


class Feed:
    """Games from the sites, page after page as you scroll down (like the desktop's All games page): the next page
    of every site that has more is fetched when the focus nears the end."""

    def __init__(self, w, sids: list[str], query: str = "", genre: str | None = None, on_change=None, sort=None):
        from ezgd.catalog.search import SortKey
        self.w = w
        self.sids = list(sids)
        self.query = query
        self.genre = genre
        self.sort = sort or (SortKey.RELEVANCE if query else SortKey.RECENT)
        self.games: dict[str, object] = {}
        self.groups: list = []
        self.pages: dict[str, int] = {}
        self.has_more: dict[str, bool] = {}
        self.inflight: set[str] = set()
        self.errors: dict[str, str] = {}
        self.on_change = on_change
        self.closed = False

    @property
    def busy(self) -> bool:
        return bool(self.inflight)

    @property
    def more(self) -> bool:
        return any(self.has_more.get(s, True) and s not in self.errors for s in self.sids)

    def load_more(self) -> None:
        b = self.w.bridge
        for sid in self.sids:
            if sid in self.inflight or sid in self.errors or not self.has_more.get(sid, True):
                continue
            n = self.pages.get(sid, 0) + 1
            self.pages[sid] = n
            self.inflight.add(sid)
            coro = b.core.search(self.query, n, [sid]) if self.query else b.core.latest(n, [sid], self.genre)
            b.call(coro, lambda res, s=sid: self._loaded(s, res), lambda e, s=sid: self._failed(s, e), owner=self.w)

    def seed(self, games) -> None:
        """Games the app already knows (its catalog): shown at once, while the sites are asked for more."""
        for g in games:
            if not self.sids or g.source in self.sids:
                self.games.setdefault(g.id, g)
        self._regroup()

    def set_sort(self, sort) -> None:
        self.sort = sort
        self._regroup()

    def _loaded(self, sid: str, res) -> None:
        if self.closed:
            return
        self.inflight.discard(sid)
        for g in res.games:
            self.games.setdefault(g.id, g)
        self.has_more[sid] = bool(res.has_more.get(sid, False)) and bool(res.games)
        if sid in (res.errors or {}):
            self.errors[sid] = res.errors[sid]
        self._regroup()

    def _failed(self, sid: str, err) -> None:
        if self.closed:
            return
        self.inflight.discard(sid)
        self.errors[sid] = str(err) or type(err).__name__
        self._regroup()

    def _regroup(self) -> None:
        from ezgd.catalog.search import Filters, filter_and_group
        self.groups = filter_and_group(self.games.values(), Filters(query=self.query), self.w.actions.installed_keys,
                                       self.sort)
        if self.on_change:
            self.on_change(self)


class StorePage(Page):
    """The Store: search every site, filters (Discover, New on the sites, OnlineFix's picks, one per site, genre)
    and grids that keep loading as you scroll. A on a game opens its page.

    Rows: 0 = search bar, 1 = filter chips, 2 = the content (Discover's shelves or a grid)."""

    def __init__(self, w):
        super().__init__(w)
        self.loaded = False
        self.loading = False
        self._all_shelves: list[tuple[str, list, str | None]] = []   # (title, [GameGroup | SeeAll], filter key)
        self._vis: dict = {}                         # see _candidates
        self._views: dict[str, dict] = {}            # see _stable
        self._shelf_games: dict = {}
        self._cands_n = 0
        self.sections: dict[str, tuple[str, list]] = {}         # featured section key → (title, games)
        self.query = ""
        self.genre: str | None = None
        self.filter = "discover"                     # the active filter (chip) key
        self.chip = 0                                # the focused chip
        self.feed: Feed | None = None
        self.row = 2
        self.shelf = 0                               # Discover: the focused shelf
        self.cols: dict[int, int] = {}               # Discover: focused tile per shelf
        self.gi = 0                                  # grids: the focused tile
        self._all_sort = None                        # "All games": the order chosen last
        self.hscroll: dict[int, float] = {}
        self._gen = 0
        from ezgd.ui import ratings
        self.ratings = ratings.store(w.bridge)          # (the window repaints when answers come: see _Couch)

    # ------------------------------------------------------------ filters
    def chips(self) -> list[tuple[str, str]]:
        """(key, label) of every filter chip, in order."""
        out = []
        if self.query:
            out.append(("search", f"“{self.query}”"))
        out += [("discover", "Discover"), ("all", "All games"), ("new", "New on the sites")]
        out += [(f"sec:{k}", title) for k, (title, _g) in self.sections.items()]
        out += [(f"site:{sid}", theme.source_name(sid)) for sid in self._sources()]
        out.append(("genre", f"Genre: {self.genre}" if self.genre else "Genre ▾"))
        if self.feed is not None:
            out.append(("sort", f"Sort: {SORT_NAMES.get(self.feed.sort, 'Newest')} ▾"))
        return out

    def _sources(self) -> list[str]:
        enabled = self.w.actions.settings.get("sources_enabled") or {}
        return [s for s in theme.SOURCE_NAMES if enabled.get(s, True)]

    def set_filter(self, key: str) -> None:
        if key == "genre":
            self._choose_genre()
            return
        if key == "sort":
            self._choose_sort()
            return
        if key != "search" and self.query:
            self.query = ""
        if self.feed is not None:
            self.feed.closed = True
            self.feed = None
        self._views = {k: v for k, v in self._views.items() if not k.startswith("grid|")}   # a fresh grid
        self.filter = key
        self.gi = 0
        self._gs_t = self._gs = 0.0
        if key.startswith("site:"):
            self.feed = Feed(self.w, [key[5:]], on_change=self._feed_changed)
        elif key == "new":
            self.feed = Feed(self.w, self._sources(), on_change=self._feed_changed)
        elif key == "all":
            # every game from every site: what the app already knows at once, then page after page from all sites
            self.feed = Feed(self.w, self._sources(), on_change=self._feed_changed, sort=self._all_sort)
            feed = self.feed
            b = self.w.bridge
            b.call(b.core.cached_recent(5000), lambda games, f=feed: f.seed(games) if not f.closed else None,
                   lambda _e: None, owner=self.w)
        elif key == "genre:set":
            self.feed = Feed(self.w, self._sources(), genre=self.genre, on_change=self._feed_changed)
            self.filter = "genre"
        elif key == "search":
            self.feed = Feed(self.w, self._sources(), query=self.query, on_change=self._feed_changed)
        if self.feed is not None:
            self.feed.load_more()
        keys = [k for k, _l in self.chips()]
        self.chip = keys.index(self.filter) if self.filter in keys else 0
        self.w.backdrop.refresh()
        self.w.update()

    def _choose_sort(self) -> None:
        from ezgd.catalog.search import SortKey
        options = [(SortKey.RECENT, "Newest first"), (SortKey.TITLE, "A – Z"),
                   (SortKey.SOURCES, "On the most sites")]
        if self.query:
            options.insert(0, (SortKey.RELEVANCE, "Best match"))

        def pick(sort) -> None:
            self.w.menus.close()
            if self.feed is not None:
                if self.filter == "all":
                    self._all_sort = sort
                self.gi = 0
                self._focus_key = None
                self.feed.set_sort(sort)
            self.row = 2
        rows = [(("✓  " if self.feed is not None and self.feed.sort == k else "") + t, lambda k=k: pick(k), "ghost",
                 "") for k, t in options]
        rows.append(("Close", self.w.menus.close, "ghost", ""))
        self.w.menus.menu("Sort", rows)

    def _choose_genre(self) -> None:
        b = self.w.bridge

        def got(genres: list[str]) -> None:
            if not genres:
                self.w.menus.message("No genres yet", "The sites have not listed genres yet — try again in a moment.")
                return
            rows = [(g, lambda g=g: self._pick_genre(g), "ghost", "") for g in genres[:80]]
            rows.append(("Close", self.w.menus.close, "ghost", ""))
            self.w.menus.menu("Genre", rows, text="Show only games of one genre.")
        b.call(b.core.genres(), got, lambda e: self.w.menus.message("Could not load the genres", str(e)), owner=self.w)

    def _pick_genre(self, genre: str) -> None:
        self.w.menus.close()
        self.genre = genre
        self.set_filter("genre:set")
        self.row = 2

    def _feed_changed(self, feed: Feed) -> None:
        if feed is not self.feed:
            return
        self.items_changed()

    def keep_focus(self) -> None:
        """New pages (or controller checks) changed the grid: the focused game stays focused."""
        old = getattr(self, "_focus_key", None)
        items = self._grid_items()
        if old is not None and self._grid():
            pos = next((i for i, g in enumerate(items) if g.key == old), None)
            if pos is not None:
                self.gi = pos
        self.gi = max(0, min(self.gi, len(items) - 1))
        self._art(items[max(0, self.gi - 6):self.gi + 30])
        self.w.backdrop.refresh()
        self.w.update()

    # --------------------------------------------------------------- data
    def activate(self) -> None:
        if not self.loaded and not self.loading:
            self.reload()

    def reload(self) -> None:
        from ezgd.catalog.search import group_duplicates
        self.loading = True
        b = self.w.bridge
        state = {"featured": None, "recent": [], "live": []}

        def build() -> None:
            shelves = []
            sections = {}
            for sec in (state["featured"] or []):
                if sec.games:
                    sections[sec.key] = (sec.title, list(sec.games))
            new = list(state["live"]) + [g for g in state["recent"] if g.id not in {x.id for x in state["live"]}]
            new.sort(key=lambda g: -(g.published_at or g.updated_at or g.cached_at or 0))
            if new:
                groups = group_duplicates(new[:40])
                shelves.append(("New on the sites", groups + [SeeAll("new", "New on the sites", len(groups))], "new"))
            for key, (title, games) in sections.items():
                groups = group_duplicates(games)
                shelves.append((title, groups + [SeeAll(f"sec:{key}", title, len(groups))], f"sec:{key}"))
            self.sections = sections
            self._all_shelves = shelves
            self.loaded = True
            self._art(g for _t, gs, _k in shelves for g in gs[:14])
            self.shelf = min(self.shelf, max(0, len(shelves) - 1))
            self.w.backdrop.refresh()
            self.w.update()

        def featured(res) -> None:
            sections, _at, _err = res
            state["featured"] = sections
            build()

        def cached(games) -> None:
            state["recent"] = list(games)
            build()

        def live(res) -> None:
            state["live"] = list(res.games)
            self.loading = False
            build()

        def failed(_e) -> None:
            self.loading = False
            build()
        b.call(b.core.featured(), featured, lambda _e: build(), owner=self.w)
        b.call(b.core.cached_recent(40), cached, lambda _e: None, owner=self.w)
        b.call(b.core.latest(1), live, failed, owner=self.w)

    def _art(self, groups) -> None:
        groups = [g for g in groups if not isinstance(g, SeeAll)]
        self.w.covers.load([self.w.covers.group_app_id(g) for g in groups])
        if not self.controller_only():               # (otherwise the controller check finds their App IDs)
            self.w.covers.find_apps_by_title(groups)

    def search(self, text: str) -> None:
        text = text.strip()
        if not text:
            if self.query:
                self.clear_search()
            return
        self.query = text
        self.row = 2
        self.set_filter("search")

    def clear_search(self) -> None:
        self.query = ""
        self.set_filter("discover")

    def open_keyboard(self, first: str = "") -> None:
        self.w.keyboard = Keyboard(self.w, "Search every site", self.search,
                                   text=(self.query + first) if first else self.query, done_label="Search")

    def type_text(self, text: str) -> bool:
        if text.isprintable() and text.strip() and text != "/":
            self.open_keyboard(text)
            return True
        return False

    # ----------------------------------------------------------- geometry
    def _tile_size(self) -> tuple[float, float, float]:
        s = self.s
        th = min(self.w.height() * 0.25, 270 * s, max(130 * s, self.w.height() - 470 * s))    # (big interfaces)
        return th * 2 / 3, th, 26 * s

    def _grid_cols(self) -> int:
        tw, _th, gap = self._tile_size()
        left = 72 * self.s
        return max(1, int((self.w.width() - 2 * left + gap) // (tw + gap)))

    # ------------------------------------------------- controller games only
    def controller_only(self) -> bool:
        return bool(self.w.actions.settings.get("couch_controller_only", True))

    PAGE = 50                                        # games added to a grid at a time

    def _candidates(self, groups: list, need: int) -> list:
        """The games that may be shown, in the chosen order. With "controller games only" (the default): those
        Steam lists with full or partial controller support — games that are not on Steam, or need a mouse and
        keyboard, stay hidden. Only as many games are checked as the screen needs (``need``), plus some ahead."""
        if not self.controller_only():
            return groups
        w = self.w
        key = id(groups)
        hit = self._vis.get(key)
        if hit is not None and hit[0] is groups and hit[1] == (len(groups), w.pad_games.ctl_version, need):
            return hit[2]
        ok = ("full", "partial")
        out, unknown = [], []
        for g in groups:
            if isinstance(g, SeeAll):
                out.append(g)
                continue
            info = w.pad_games.controller.get(g.key)
            if info is not None and not info.get("pending"):
                if info.get("controller") in ok:
                    out.append(g)
            elif len(out) + len(unknown) < need + 60:
                unknown.append(g)
        w.pad_games.want_controller(unknown)
        if len(self._vis) > 12:
            self._vis.clear()
        self._vis[key] = (groups, (len(groups), w.pad_games.ctl_version, need), out)
        return out

    def _stable(self, view: str, cands: list, cap: int | None = None) -> list:
        """What a grid or shelf shows: games are only ever added at the end — never moved or taken away while you
        look around (answers and new pages from the sites used to re-sort the screen all the time). A grid shows
        ``PAGE`` games; the next ``PAGE`` come when you reach the bottom."""
        st = self._views.get(view)
        if st is None:
            st = self._views[view] = {"keys": [], "limit": self.PAGE, "out": None}
        keys = st["keys"]
        limit = cap if cap is not None else st["limit"]
        if st["out"] is not None and st["out"][0] is cands and st["out"][1] == (len(cands), limit):
            return st["out"][2]
        games = [g for g in cands if not isinstance(g, SeeAll)]
        if len(keys) < limit:
            seen = set(keys)
            for g in games:
                if len(keys) >= limit:
                    break
                if g.key not in seen:
                    keys.append(g.key)
                    seen.add(g.key)
        by_key = {g.key: g for g in games}
        out = [by_key[k] for k in keys if k in by_key]
        st["out"] = (cands, (len(cands), limit), out)
        st["more"] = len(games) > len(keys)
        return out

    def _view(self) -> str:
        sort = self.feed.sort if self.feed is not None else None
        return f"grid|{self.filter}|{self.query}|{self.genre}|{sort}|{self.controller_only()}"

    @property
    def shelves(self) -> list[tuple[str, list, str | None]]:
        out = []
        for t, gs, k in self._all_shelves:
            cached = self._shelf_games.get(k)
            if cached is None or cached[0] is not gs:
                cached = self._shelf_games[k] = (gs, [g for g in gs if not isinstance(g, SeeAll)])
            games = cached[1]
            shown = self._stable(f"shelf|{k}|{self.controller_only()}", self._candidates(games, len(games)),
                                 cap=len(games))
            out.append((t, shown + [g for g in gs if isinstance(g, SeeAll)], k))
        self.shelf = max(0, min(self.shelf, len(out) - 1))
        return out

    def _raw_grid(self) -> list:
        if self.filter.startswith("sec:"):
            from ezgd.catalog.search import group_duplicates
            sec = self.sections.get(self.filter[4:])
            if sec is None:
                return []
            cache = getattr(self, "_sec_cache", None)
            if cache is None or cache[0] != self.filter:
                self._sec_cache = (self.filter, group_duplicates(sec[1]))
            return self._sec_cache[1]
        return self.feed.groups if self.feed is not None else []

    def _grid_items(self) -> list:
        view = self._view()
        st = self._views.get(view) or {}
        limit = st.get("limit", self.PAGE)
        cands = self._candidates(self._raw_grid(), limit + self.PAGE)     # the next page is checked ahead
        self._cands_n = len(cands)
        return self._stable(view, cands)

    def more_games(self) -> bool:
        """Is there a next page (already found, or the sites / the controller check may still bring one)?"""
        st = self._views.get(self._view()) or {}
        feed = self.feed
        return bool(st.get("more")) or (feed is not None and (feed.more or feed.busy)) or \
            (self.controller_only() and self.w.pad_games.checking_controllers())

    def next_page(self) -> bool:
        """At the bottom: the next PAGE games. True when there were more to show right away."""
        st = self._views.get(self._view())
        if st is None:
            return False
        n = len(self._grid_items())
        if n < st["limit"]:
            return False                             # this page is not full yet: what comes, comes here
        st["limit"] += self.PAGE
        feed = self.feed
        if feed is not None and not feed.busy and feed.more and self._cands_n < st["limit"] + self.PAGE:
            feed.load_more()
        return len(self._grid_items()) > n

    def unload_far(self) -> None:
        """Only the page of 50 you are on and its neighbours keep their pictures; the others are unloaded (their
        games stay where they were — just their pictures load again when you come back)."""
        if not self._grid():
            return
        items = self._grid_items()
        page = self.gi // self.PAGE
        if getattr(self, "_loaded_page", None) == (self._view(), page):
            return
        self._loaded_page = (self._view(), page)
        self.w.tiles.unload_except(items[max(0, (page - 1) * self.PAGE):(page + 2) * self.PAGE])

    def items_changed(self) -> bool:
        """Answers came in (pages, controller checks): repaint only when what is on screen changed."""
        items = self._grid_items() if self._grid() else [g for _t, gs, _k in self.shelves for g in gs]
        sig = tuple(id(g) for g in items)
        if sig == getattr(self, "_shown_sig", None):
            return False
        self._shown_sig = sig
        self.keep_focus()
        return True

    def _grid(self) -> bool:
        return self.filter != "discover"

    def _focused_group(self):
        if self.row != 2:
            return None
        if self._grid():
            items = self._grid_items()
            return items[min(self.gi, len(items) - 1)] if items else None
        if not self.shelves:
            return None
        _t, groups, _k = self.shelves[min(self.shelf, len(self.shelves) - 1)]
        c = min(self.cols.get(self.shelf, 0), len(groups) - 1)
        return groups[c] if groups else None

    def background(self) -> str | None:
        g = self._focused_group()
        if g is None or isinstance(g, SeeAll):
            return None
        return self.w.covers.group_hero(g)

    # ------------------------------------------------------------- input
    def _cycle(self, d: int) -> None:
        """LT / RT: the previous / next filter, right away (the genre chip is chosen with A)."""
        keys = [k for k, _l in self.chips() if k not in ("genre", "sort", "search")]
        cur = self.filter if self.filter in keys else "discover"
        nxt = keys[(keys.index(cur) + d) % len(keys)]
        self.set_filter(nxt)
        self.row = 2

    def _activate(self, g) -> None:
        if isinstance(g, SeeAll):
            self.set_filter(g.filter_key)
            self.row = 2
        elif g is not None:
            self.w.open_game(g.entries)

    def command(self, name: str) -> str | None:
        chips = self.chips()
        if name in ("lt", "rt"):
            self._cycle(1 if name == "rt" else -1)
            return None
        if name == "x":
            self.open_keyboard()
            return None
        if name == "b":
            if self.row == 1 or (self.row == 2 and self.filter != "discover"):
                if self.query:
                    self.clear_search()
                elif self.filter != "discover":
                    self.set_filter("discover")
                self.row = 2
                return None
            if self.row == 0:
                self.row = 2
                return None
            return "back"
        if self.row == 0:
            if name == "a":
                self.open_keyboard()
            elif name == "down":
                self.row = 1
            elif name == "up":
                return "top"
            return None
        if self.row == 1:
            if name in ("left", "right"):
                self.chip = max(0, min(len(chips) - 1, self.chip + (1 if name == "right" else -1)))
            elif name == "a":
                self.set_filter(chips[self.chip][0])
                if chips[self.chip][0] not in ("genre", "sort"):
                    self.row = 2
            elif name == "down":
                self.row = 2
            elif name == "up":
                self.row = 0
            return None
        # the content
        if self._grid():
            items = self._grid_items()
            n = len(items)
            cols = self._grid_cols()
            if name == "up":
                if self.gi >= cols:
                    self.gi -= cols
                else:
                    self.row = 1
            elif name == "down" and n:
                if self.gi + cols < n:
                    self.gi += cols
                elif self.gi // cols < (n - 1) // cols:
                    self.gi = n - 1
                elif self.next_page():                   # at the bottom: the next 50 games
                    items = self._grid_items()
                    n = len(items)
                    self.gi = min(n - 1, self.gi + cols)
            elif name in ("left", "right") and n:
                self.gi = max(0, min(n - 1, self.gi + (1 if name == "right" else -1)))
            elif name == "a" and n:
                self._activate(items[min(self.gi, n - 1)])
            if n:
                self._focus_key = items[min(self.gi, n - 1)].key
                self._art(items[max(0, self.gi - 6):self.gi + 24])
                self.unload_far()
        else:
            if name == "up":
                if self.shelf > 0:
                    self.shelf -= 1
                else:
                    self.row = 1
            elif name == "down" and self.shelf < len(self.shelves) - 1:
                self.shelf += 1
            elif name in ("left", "right") and self.shelves:
                groups = self.shelves[self.shelf][1]
                c = self.cols.get(self.shelf, 0) + (1 if name == "right" else -1)
                self.cols[self.shelf] = max(0, min(len(groups) - 1, c))
                c = self.cols[self.shelf]
                if c >= 8:
                    self._art(groups[c - 2:c + 10])
            elif name == "a":
                self._activate(self._focused_group())
        self.w.backdrop.refresh()
        return None

    def hit(self, idx: int, click: bool) -> None:
        if idx == -1:
            self.row = 0
            if click:
                self.open_keyboard()
            return
        if idx <= -100:                                  # a filter chip
            self.row, self.chip = 1, -100 - idx
            if click:
                key = self.chips()[self.chip][0]
                self.set_filter(key)
                if key not in ("genre", "sort"):
                    self.row = 2
            return
        was = (self.row, self.shelf, self.cols.get(self.shelf, 0), self.gi)
        self.row = 2
        if self._grid():
            self.gi = idx
        else:
            self.shelf, col = divmod(idx, 10000)
            self.cols[self.shelf] = col
        self.w.backdrop.refresh()
        if click and was == (self.row, self.shelf, self.cols.get(self.shelf, 0), self.gi):
            self._activate(self._focused_group())

    def hints(self) -> list[tuple[str, str]]:
        if self.row == 0:
            return [("a", "Type to search"), ("b", "Back")]
        if self.row == 1:
            return [("lr", "Choose"), ("a", "Show"), ("b", "Discover" if self.filter != "discover" else "Back")]
        h = [("a", "Open"), ("x", "Search"), ("lt", ""), ("rt", "Filter")]
        h.append(("b", "Clear search" if self.query else "Discover" if self.filter != "discover" else "Back"))
        return h

    # ------------------------------------------------------------- paint
    def paint(self, p: QPainter) -> None:
        w = self.w
        s, W, H = self.s, w.width(), w.height()
        left = 72 * s
        active = w.zone == "main" and w.overlay is None and w.keyboard is None
        y = 96 * s + 10 * s
        # search bar
        bar = QRectF(left, y, min(720 * s, W - 2 * left), 60 * s)
        focused = active and self.row == 0
        path = QPainterPath()
        path.addRoundedRect(bar, 30 * s, 30 * s)
        p.fillPath(path, QColor(255, 255, 255, 235) if focused else QColor(0, 0, 0, 130))
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 255 if focused else 60), (3 if focused else 1.5) * s))
        p.drawPath(path)
        p.setFont(w._font(22 * s, 600))
        p.setPen(QColor(11, 13, 19) if focused else QColor(255, 255, 255, 230 if self.query else 150))
        p.drawText(bar.adjusted(28 * s, 0, -28 * s, 0), Qt.AlignLeft | Qt.AlignVCenter,
                   "🔍   " + (self.query if self.query else "Search games on every site"))
        w._hit.append((bar, "page", -1))
        p.setFont(w._font(17 * s, 600))
        p.setPen(QColor(255, 255, 255, 150))
        p.drawText(QRectF(bar.right() + 28 * s, y, W - bar.right() - 140 * s, 60 * s), Qt.AlignLeft | Qt.AlignVCenter,
                   self._status())
        # filter chips
        y += 60 * s + 16 * s
        self._paint_chips(p, QRectF(left, y, W - 2 * left, 46 * s), active)
        top = y + 46 * s + 28 * s
        bottom = H - 76 * s - 10 * s
        if self._grid():
            self._paint_grid(p, top, bottom, active)
        else:
            self._paint_shelves(p, top, bottom, active)

    def _status(self) -> str:
        if self._grid():
            items = self._grid_items()
            n = len(items)
            feed = self.feed
            if feed is not None and feed.busy and not n:
                return "Searching every site…" if self.query else "Loading…"
            text = f"{n} game{'s' if n != 1 else ''}" + (f" for “{self.query}”" if self.query else "")
            if self.controller_only():
                text += " with controller support"
            filling = n < (self._views.get(self._view()) or {}).get("limit", self.PAGE)
            if filling and self.controller_only() and self.w.pad_games.checking_controllers():
                text += " · checking more…"
            elif filling and feed is not None and feed.busy:
                text += " · loading more…"
            elif feed is not None and feed.errors and len(feed.errors) == len(feed.sids):
                text += " · the site did not answer"
            elif feed is not None and feed.errors:
                text += f" · {len(feed.errors)} site(s) did not answer"
            return text
        if self.loading and not self.shelves:
            return "Loading what the sites offer…"
        if self.controller_only():
            return "Games with controller support" + (" · checking more…" if self.w.pad_games.checking_controllers()
                                                      else "")
        return ""

    def _paint_chips(self, p: QPainter, rect: QRectF, active: bool) -> None:
        w, s = self.w, self.s
        chips = self.chips()
        f = w._font(18 * s, 700)
        wkey = (tuple(chips), round(s, 3))
        if getattr(self, "_chip_w", (None,))[0] != wkey:
            fm = QFontMetrics(f)
            self._chip_w = (wkey, [fm.horizontalAdvance(label) + 44 * s for _k, label in chips])
        widths = self._chip_w[1]
        xs, x = [], 0.0
        for cw in widths:
            xs.append(x)
            x += cw + 12 * s
        total = x - 12 * s
        self.chip = max(0, min(self.chip, len(chips) - 1))
        target = getattr(self, "_cs_t", 0.0)
        cl, cr = xs[self.chip], xs[self.chip] + widths[self.chip]
        if cl - target < 0:
            target = max(0.0, cl - 60 * s)
        elif cr - target > rect.width():
            target = cr - rect.width() + 60 * s
        self._cs_t = max(0.0, min(target, max(0.0, total - rect.width())))
        off = self._smooth("_cs", self._cs_t)
        focus = self.chip if active and self.row == 1 else -1
        m = 12 * s                                       # room for the focus glow around the strip
        clip = rect.adjusted(-10 * s, -10 * s, 10 * s, 10 * s)
        p.save()
        p.setClipRect(clip, Qt.IntersectClip)
        # the whole strip is drawn once and then only copied (text and glows every frame were slow at 4K)
        w.frames.blit(p, rect.left() - off - m, rect.top() - m,
                      ("chips", tuple(chips), self.filter, focus, round(s, 3), theme.CURRENT.accent),
                      total + 2 * m, rect.height() + 2 * m,
                      lambda q: self._draw_chips(q, chips, xs, widths, QRectF(m, m, total, rect.height()), focus, f),
                      clip=clip)
        p.restore()

    def _draw_chips(self, p: QPainter, chips, xs, widths, rect: QRectF, focus: int, f) -> None:
        w, s = self.w, self.s
        p.setFont(f)
        for i, (key, label) in enumerate(chips):
            r = QRectF(rect.left() + xs[i], rect.top(), widths[i], rect.height())
            selected = key == self.filter
            focused = i == focus
            path = QPainterPath()
            path.addRoundedRect(r, r.height() / 2, r.height() / 2)
            if focused:
                for k in range(3, 0, -1):
                    gp = QPainterPath()
                    rr = r.adjusted(-k * 3 * s, -k * 3 * s, k * 3 * s, k * 3 * s)
                    gp.addRoundedRect(rr, rr.height() / 2, rr.height() / 2)
                    p.fillPath(gp, QColor(255, 255, 255, 34))
                p.fillPath(path, QColor(255, 255, 255, 240))
                p.setPen(QColor(11, 13, 19))
            elif selected:
                p.fillPath(path, QColor(theme.CURRENT.accent))
                p.setPen(QColor("white"))
            else:
                p.fillPath(path, QColor(255, 255, 255, 26))
                p.setPen(QColor(255, 255, 255, 210))
            if key.startswith("site:"):                  # the site's colour, like the tags on the tiles
                dot = QRectF(r.left() + 14 * s, r.center().y() - 5 * s, 10 * s, 10 * s)
                p.save()
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(theme.SOURCE_COLORS.get(key[5:], theme.CURRENT.accent)))
                p.drawEllipse(dot)
                p.restore()
                p.drawText(r.adjusted(18 * s, 0, 0, 0), Qt.AlignCenter, label)
            else:
                p.drawText(r, Qt.AlignCenter, label)
            w._hit.append((r, "page", -100 - i))

    def _group_tile(self, p: QPainter, g, r: QRectF, focused: bool, idx: int) -> None:
        if isinstance(g, SeeAll):
            self._see_all_tile(p, g, r, focused, idx)
            return
        game = g.primary
        badge = ("IN LIBRARY", theme.CURRENT.success) if game.dedup_key in self.w.actions.installed_keys else None
        self.w.tiles.art_tile(p, r, focused, self.w.covers.group_capsule(g), game.cover_url, g.title, badge, False,
                              ("page", idx), tags=source_tags(g) + self._linux_tag(g))

    def _linux_tag(self, g) -> list[tuple[str, str]]:
        """How well the game runs on Linux (ProtonDB players) as one more pill on its tile."""
        from ezgd.ui.ratings import LEVEL_COLORS
        r = self.ratings.get(g)
        if r is None:
            app = self.w.covers.group_app_id(g)
            self.ratings.want((g,), app_ids={g.key: app} if app else None)
            return []
        return [(r["label"], LEVEL_COLORS[r["level"]])] if r["level"] != "few" else []

    def _see_all_tile(self, p: QPainter, g: SeeAll, r: QRectF, focused: bool, idx: int) -> None:
        w, s = self.w, self.s
        if focused:
            w.tiles.focus_rect = r.adjusted(-r.width() * 0.04, -r.height() * 0.04, r.width() * 0.04, r.height() * 0.04)
            grow = 1.0 + 0.06 * w.frames.focus_anim
            c = r.center()
            r = QRectF(c.x() - r.width() * grow / 2, c.y() - r.height() * grow / 2, r.width() * grow,
                       r.height() * grow)
        path = QPainterPath()
        path.addRoundedRect(r, 12 * s, 12 * s)
        p.fillPath(path, QColor(255, 255, 255, 235) if focused else QColor(255, 255, 255, 22))
        p.setPen(QColor(11, 13, 19) if focused else QColor("white"))
        p.setFont(w._font(24 * s, 800))
        p.drawText(r.adjusted(0, 0, 0, -30 * s), Qt.AlignCenter, "See all  ›")
        p.setFont(w._font(16 * s, 600))
        p.setPen(QColor(11, 13, 19, 170) if focused else QColor(255, 255, 255, 160))
        p.drawText(r.adjusted(14 * s, 40 * s, -14 * s, 0), Qt.AlignCenter | Qt.TextWordWrap, g.title)
        w._hit.append((r, "page", idx))

    def _paint_shelves(self, p: QPainter, top: float, bottom: float, active: bool) -> None:
        w = self.w
        s, W = self.s, w.width()
        left = 72 * s
        tw, th, gap = self._tile_size()
        block = 44 * s + th + 92 * s
        if not self.shelves:
            p.setFont(w._font(22 * s))
            p.setPen(QColor(255, 255, 255, 170))
            text = "Loading…" if self.loading else "The sites could not be reached. Search still tries them."
            if self._all_shelves and self.controller_only():
                text = "Checking which games work with a controller…" if self.w.pad_games.checking_controllers() else \
                    "No games with controller support here. (Settings → Advanced settings → Store shows every game.)"
            p.drawText(QRectF(left, top + 20 * s, W - 2 * left, 40 * s), Qt.AlignLeft | Qt.AlignVCenter, text)
            return
        view = bottom - top
        target = getattr(self, "_vs_t", 0.0)
        fr = self.shelf
        if fr * block < target:
            target = fr * block
        elif fr * block + block - target > view:
            target = fr * block + block - view
        self._vs_t = max(0.0, target)
        off = self._smooth("_vs", self._vs_t)
        p.save()
        p.setClipRect(QRectF(0, top - 20 * s, W, bottom - top + 20 * s), Qt.IntersectClip)
        focused_draw = None
        for k, (title, groups, _key) in enumerate(self.shelves):
            y = top + k * block - off
            if y > bottom or y + block < top - 40 * s:
                continue
            p.setFont(w._font(19 * s, 800))
            p.setPen(QColor(255, 255, 255, 215 if k == self.shelf else 150))
            p.drawText(QRectF(left, y, W, 32 * s), Qt.AlignLeft | Qt.AlignVCenter, title.upper())
            c = min(self.cols.get(k, 0), len(groups) - 1)
            tgt = max(0.0, c * (tw + gap) - (W * 0.33 - left))
            tgt = min(tgt, max(0.0, len(groups) * (tw + gap) - gap - (W - 2 * left)))
            cur = self.hscroll[k] = w.frames.ease((id(self), "shelf", k), self.hscroll.get(k, 0.0), tgt)
            ty = y + 44 * s
            for j, g in enumerate(groups):
                x = left + j * (tw + gap) - cur
                if x > W or x + tw < 0:
                    continue
                r = QRectF(x, ty, tw, th)
                if active and self.row == 2 and k == self.shelf and j == c:
                    focused_draw = (g, r, k * 10000 + j)
                    continue
                self._group_tile(p, g, r, False, k * 10000 + j)
        if focused_draw is not None:
            g, r, idx = focused_draw
            self._group_tile(p, g, r, True, idx)
            if not isinstance(g, SeeAll):
                self._caption(p, g, r)
        p.restore()

    def _caption(self, p: QPainter, g, r: QRectF) -> None:
        s = self.s
        p.setFont(self.w._font(17 * s, 700))
        p.setPen(QColor("white"))
        p.drawText(QRectF(r.left() - 40 * s, r.bottom() + 12 * s, r.width() + 80 * s, 26 * s), Qt.AlignCenter,
                   QFontMetrics(p.font()).elidedText(g.primary.title, Qt.ElideRight, int(r.width() + 80 * s)))
        bits = [g.primary.version, g.primary.size_text]
        sub = " · ".join(b for b in bits if b)
        if sub:
            p.setFont(self.w._font(14 * s, 600))
            p.setPen(QColor(255, 255, 255, 160))
            p.drawText(QRectF(r.left() - 40 * s, r.bottom() + 38 * s, r.width() + 80 * s, 22 * s), Qt.AlignCenter,
                       QFontMetrics(p.font()).elidedText(sub, Qt.ElideRight, int(r.width() + 80 * s)))

    def _paint_grid(self, p: QPainter, top: float, bottom: float, active: bool) -> None:
        w = self.w
        s, W = self.s, w.width()
        tw, th, gap = self._tile_size()
        cols = self._grid_cols()
        left = 72 * s + 6 * s
        hgap = (W - 2 * left - cols * tw) / (cols - 1) if cols > 1 else gap    # columns spread edge to edge
        items = self._grid_items()
        feed = self.feed
        if not items:
            p.setFont(w._font(22 * s))
            p.setPen(QColor(255, 255, 255, 170))
            busy = feed is not None and (feed.busy or not feed.pages)
            text = ("Searching every site…" if self.query else "Loading games…") if busy else \
                ("Nothing found. Try another name (Y), or fewer words." if self.query else
                 "No games here right now — the site may be down.")
            if self.controller_only() and not busy:
                text = ("Checking which games work with a controller…" if self.w.pad_games.checking_controllers() else
                        "No games with controller support here. (Settings → Advanced settings → Store shows every "
                        "game.)")
            p.drawText(QRectF(72 * s, top + 20 * s, W - 144 * s, 40 * s), Qt.AlignLeft | Qt.AlignVCenter, text)
            return
        n = len(items)
        i = min(self.gi, n - 1)
        rows = (n - 1) // cols + 1
        row_h = th + gap + 64 * s
        view = bottom - top
        # fetch pages from the sites until the next 50 games are ready (they are shown when you get there)
        limit = (self._views.get(self._view()) or {}).get("limit", self.PAGE)
        if feed is not None and not feed.busy and feed.more and self._cands_n < limit + self.PAGE:
            feed.load_more()
        target = getattr(self, "_gs_t", 0.0)
        rt = (i // cols) * row_h
        if rt < target:
            target = rt
        elif rt + row_h - target > view:
            target = rt + row_h - view
        self._gs_t = max(0.0, target)
        off = self._smooth("_gs", self._gs_t)
        p.save()
        p.setClipRect(QRectF(0, top - 24 * s, W, bottom - top + 24 * s), Qt.IntersectClip)
        focused_draw = None
        first = max(0, int((off - 40 * s - th) // row_h))           # only the rows on screen (not every game)
        last = min(rows - 1, int((off + view + 24 * s) // row_h) + 1)
        for k in range(first * cols, min(n, (last + 1) * cols)):
            g = items[k]
            rr, cc = divmod(k, cols)
            r = QRectF(left + cc * (tw + hgap), top + rr * row_h - off, tw, th)
            if r.top() > bottom or r.bottom() < top - 40 * s:
                continue
            if k == i and active and self.row == 2:
                focused_draw = (g, r, k)
                continue
            self._group_tile(p, g, r, False, k)
        # the end of the grid: more is loading, or that is everything
        fy = top + rows * row_h - off
        if fy < bottom:
            p.setFont(w._font(19 * s, 600))
            p.setPen(QColor(255, 255, 255, 150))
            st = self._views.get(self._view()) or {}
            if n >= st.get("limit", self.PAGE) and self.more_games():
                p.drawText(QRectF(0, fy, W, 40 * s), Qt.AlignCenter, "▼   Down for the next 50 games")
            elif self.more_games():                      # this page is still filling up
                t = time.monotonic()
                for k in range(3):
                    a = 0.35 + 0.65 * max(0.0, math.sin(t * 5 - k * 0.7))
                    p.setPen(Qt.NoPen)
                    p.setBrush(QColor(255, 255, 255, int(255 * a)))
                    p.drawEllipse(QPointF(W / 2 - 34 * s + k * 34 * s, fy + 20 * s), 8 * s, 8 * s)
                p.setBrush(Qt.NoBrush)
                w.frames.update_area(QRectF(0, fy, W, 44 * s), 60)          # only the dots move
            else:
                p.drawText(QRectF(0, fy, W, 40 * s), Qt.AlignCenter, f"That's everything — {n} games")
        if focused_draw is not None:
            g, r, idx = focused_draw
            self._group_tile(p, g, r, True, idx)
            if not isinstance(g, SeeAll):
                self._caption(p, g, r)
        p.restore()
