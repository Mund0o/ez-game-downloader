"""What the Downloads list shows of a game besides the transfer itself: its picture, how much room unpacking takes, and
what became of it in the Library."""

from __future__ import annotations

import asyncio

from ezgd.core.fsutil import install_estimate
from ezgd.core.part import CorePart


class DownloadFacts(CorePart):
    async def of(self, ids: list[int]) -> dict[int, dict]:
        """``{download id: {"cover", "unpack", "entry", "state"}}`` — ``unpack``: bytes the unpacked game takes (an
        estimate; None: not known), ``entry``: its game in the Library (None: not there), ``state``: that one's status."""
        entries = await self.core.library_entries()
        return await asyncio.to_thread(self._look, ids, entries)

    def _look(self, ids: list[int], entries) -> dict[int, dict]:
        by_download = {e.download_id: e for e in entries if e.download_id}
        by_game: dict[str, object] = {}
        for e in entries:
            if e.game_id:
                by_game.setdefault(e.game_id, e)
        out = {}
        for i in ids:
            task = self.core.downloads.tasks.get(i)
            if task is None:
                continue
            game = self.core.games.get(task.game_id) if task.game_id else None
            entry = by_download.get(i) or by_game.get(task.game_id)
            out[i] = {"cover": (game.cover_url if game else None) or (entry.cover_url if entry else None),
                      "unpack": install_estimate(game, task.total_bytes)["install_size"] if task.auto_extract else None,
                      "entry": entry.id if entry else None, "state": str(entry.status) if entry else None}
        return out
