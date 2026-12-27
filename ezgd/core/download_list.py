"""The whole Downloads list at once: cancel everything on its way, clear away what is over."""

from __future__ import annotations

import asyncio
import logging

from ezgd.core.part import CorePart
from ezgd.downloads.manager import DownloadCommandError
from ezgd.downloads.models import DownloadStatus
from ezgd.library.models import LibraryStatus

log = logging.getLogger(__name__)

OVER = (DownloadStatus.COMPLETED, DownloadStatus.CANCELLED)      # (a failed one stays: it can be tried again)


class DownloadList(CorePart):
    async def cancel_all(self) -> int:
        """Every unfinished download is cancelled and its partial data deleted. Returns how many."""
        d = self.core.downloads
        ids = [t.id for t in d.tasks.values() if not t.status.is_finished]
        if self.core.when_done.choice != "nothing":              # "all done" is not what this is: the computer stays on
            await self.core.when_done.choose("nothing")
        # the waiting ones first, or each would start as soon as the one before it makes room
        waiting = [i for i in ids if d.tasks[i].status in (DownloadStatus.QUEUED, DownloadStatus.PAUSED)]
        done = [await self._cancel(i) for i in waiting]
        done += await asyncio.gather(*(self._cancel(i) for i in ids if i not in waiting))
        return sum(done)

    async def _cancel(self, task_id: int) -> bool:
        task = self.core.downloads.tasks.get(task_id)
        if task is None or task.status.is_finished:              # (it finished, or was removed, in the meantime)
            return False
        try:
            self.core._refuse_deleting_a_game(task_id)
            delete = True
        except DownloadCommandError:                             # a game is installed in there: its files stay
            delete = False
        try:
            await self.core.downloads.cancel(task_id, delete)
            return True
        except Exception:
            log.exception("cancel all: download %s", task_id)
            return False

    async def clear_finished(self) -> int:
        """Finished and cancelled downloads leave the list; their files and games stay. One that is still being
        unpacked or added to the Library stays until that is done. Returns how many went."""
        d = self.core.downloads
        busy = d.finishing | {e.download_id for e in self.library.all() if e.status == LibraryStatus.EXTRACTING}
        gone = 0
        for i in [t.id for t in d.tasks.values() if t.status in OVER and t.id not in busy]:
            if i in d.tasks:
                await d.remove(i)
                gone += 1
        return gone
