"""A game's text in English: the maker's own words from Steam when the game is there, else translated. Kept with the
game, so each text is asked for once."""

from __future__ import annotations

import asyncio
import logging
import time

from ezgd.catalog import english, steamstore, translate
from ezgd.core.part import CorePart

log = logging.getLogger(__name__)
PAUSE = 3600                        # s without asking a translator that had enough


class InEnglish(CorePart):
    def __init__(self, core):
        super().__init__(core)
        self._one = asyncio.Lock()
        self._pause = 0.0

    async def description(self, game_id: str) -> str | None:
        """None: not to be had in English now (no connection, or the translator had enough for today)."""
        async with self._one:                                     # (two windows on one game: asked once)
            g = self.core.games.get(game_id)
            if g is None:
                return None
            known = english.description(g)
            if known is not None:
                return known
            text = g.description
            found, by = await self._from_steam(g), "steam"
            if not found:
                found, by = await self._translated(text), "translator"
            if not found:
                return None
            g = self.core.games.get(game_id) or g                 # (its page may have been read anew meanwhile)
            g.extra["english"] = {"of": text, "text": found, "by": by}
            self.core.games.save(g)
            return found

    async def _from_steam(self, g) -> str:
        try:
            found = await self.core.controller_support([(g.dedup_key, g.title, g.steam_app_id)], searches=1)
            app = (found.get(g.dedup_key) or {}).get("app")
            if not app:
                return ""
            text = (await steamstore.descriptions(self.core.client, [app])).get(int(app), "")
        except Exception as exc:                                  # noqa: BLE001  (no connection, an odd answer …)
            log.info("Steam's text for %s: %s", g.title, exc)
            return ""
        return "" if english.is_russian(text) else text

    async def _translated(self, text: str) -> str:
        if time.time() < self._pause:
            return ""
        try:
            out = await translate.to_english(self.core.client, text)
        except translate.NotNow as exc:
            self._pause = time.time() + PAUSE
            log.info("translating: %s", exc)
            return ""
        except Exception as exc:                                  # noqa: BLE001
            log.info("translating: %s", exc)
            return ""
        return "" if english.is_russian(out) else out
