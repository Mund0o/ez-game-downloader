"""Which picture stands for a game: Steam's cover and wide art, found by App ID or by the exact title."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ezgd.ui.couch.part import CouchPart
from ezgd.ui.couch.words import _numerals

if TYPE_CHECKING:
    from ezgd.ui.couch.window import CouchWindow


class Covers(CouchPart):
    def __init__(self, w: CouchWindow):
        super().__init__(w)
        self.art: dict[int, dict] = {}
        self._art_pending: set[int] = set()
        self.title_apps: dict[str, int | None] = {}      # catalog title key → Steam App ID found by title
        self._title_queue: list[str] = []
        self._title_names: dict[str, str] = {}
        self._title_inflight = 0

    def load(self, app_ids) -> None:
        """Steam artwork (portrait capsule, hero) for these App IDs, fetched once and cached on disk."""
        want = sorted({int(a) for a in app_ids if a} - set(self.art) - self._art_pending)
        for k in range(0, len(want), 50):
            chunk = want[k:k + 50]
            self._art_pending.update(chunk)
            self.bridge.call(self.bridge.core.steam_art(chunk), lambda art, c=chunk: self._loaded(art, c),
                             lambda _e, c=chunk: self._art_pending.difference_update(c), owner=self.w)

    def _loaded(self, art: dict, chunk: list | None = None) -> None:
        self.art.update({int(k): v for k, v in art.items()})
        if chunk:
            self._art_pending.difference_update(chunk)
        self.w.backdrop.refresh()
        self.w.update()

    def _capsule_for(self, app: int | None, title_key: str | None = None) -> str | None:
        """Steam's portrait cover for a game; ``"wait:…"`` while it is still being found (the tile then waits a
        moment instead of showing the site's cover and swapping it)."""
        if app:
            if app in self.art:
                return (self.art.get(app) or {}).get("capsule")
            return f"wait:app:{app}"
        if title_key is not None and title_key not in self.title_apps:
            return f"wait:title:{title_key}"
        return None

    def capsule_url(self, e) -> str | None:
        return self._capsule_for(e.steam_app_id)

    def hero_url(self, e) -> str | None:
        a = self.art.get(e.steam_app_id) or {} if e.steam_app_id else {}
        return a.get("hero") or a.get("wide") or e.cover_url

    def game_capsule(self, g) -> str | None:
        return self._capsule_for(g.steam_app_id)

    def group_app_id(self, group) -> int | None:
        """The Steam App ID of a game offered by several sites (any of them may know it, else Steam's search by
        the exact title)."""
        app = next((g.steam_app_id for g in group.entries if g.steam_app_id), None)
        return app or self.title_apps.get(group.key)

    def find_apps_by_title(self, groups) -> None:
        """Games whose site does not name their Steam App ID: ask Steam's store search for the exact title, so
        they get proper artwork too (a few at a time; only exact title matches count)."""
        new = []
        for g in groups:
            if g.key and g.key not in self.title_apps and g.key not in new and \
                    not any(x.steam_app_id for x in g.entries):
                new.append(g.key)
                self._title_names[g.key] = g.title
        # what was asked for last is on screen now: it goes first
        self._title_queue = new + [k for k in self._title_queue if k not in new]
        self._next_title_lookup()

    def _next_title_lookup(self) -> None:
        from ezgd.catalog.normalize import dedup_key
        while self._title_queue and self._title_inflight < 3 and not self.w._exiting:
            key = self._title_queue.pop(0)
            self._title_inflight += 1

            def done(res, key=key) -> None:
                self._title_inflight -= 1
                hit = next((r["appid"] for r in res or [] if _numerals(dedup_key(r.get("name") or ""))
                            == _numerals(key)), None)
                self.title_apps[key] = hit
                if hit:
                    self.load([hit])
                self._next_title_lookup()

            def failed(_e, key=key) -> None:
                self._title_inflight -= 1
                self.title_apps[key] = None
                self._next_title_lookup()
            self.bridge.call(self.bridge.core.steam_search(self._title_names.get(key) or key), done, failed,
                             owner=self.w)

    def group_capsule(self, group) -> str | None:
        return self._capsule_for(self.group_app_id(group), group.key)

    def group_hero(self, group) -> str | None:
        app = self.group_app_id(group)
        a = self.art.get(app) or {} if app else {}
        return a.get("hero") or a.get("wide") or group.primary.cover_url

    def game_hero(self, g) -> str | None:
        a = self.art.get(g.steam_app_id) or {} if g.steam_app_id else {}
        return a.get("hero") or a.get("wide") or g.cover_url
