"""When every download is done: nothing, sleep, or shut the computer down.

"Done" means all of it: downloaded, unpacked and in the Library. The choice is for this once — it is not saved, and it is
back to nothing after it was carried out, so a computer never turns itself off weeks later. Before anything happens there
is a minute in which it can be stopped, and it waits while a game is running."""

from __future__ import annotations

import asyncio
import logging
import time

from ezgd.core.part import CorePart
from ezgd.platform import power

log = logging.getLogger(__name__)

CHOICES = {"nothing": "Do nothing", "sleep": "Sleep", "shutdown": "Shut down"}
DOING = {"sleep": "going to sleep", "shutdown": "shutting down"}


class WhenDone(CorePart):
    COUNTDOWN = 60.0
    SETTLE = 5.0                   # s without work before it counts as done (between a download and its unpacking)

    def __init__(self, core, clock=time.monotonic, act=None):
        super().__init__(core)
        self._clock = clock
        self._act = act or {"sleep": power.sleep, "shutdown": power.shut_down}
        self.choice = "nothing"
        self._worked = False                    # there was something to wait for since the choice was made
        self._idle_since: float | None = None
        self._until: float | None = None        # the countdown is running
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------ the user's side
    async def choose(self, what: str) -> dict:
        if what not in CHOICES:
            raise ValueError(f"unknown choice {what}")
        self.choice, self._worked, self._idle_since, self._until = what, False, None, None
        log.info("when all downloads are done: %s", what)
        if what == "nothing":
            self.stop()
        elif self._task is None or self._task.done():
            self._task = asyncio.create_task(self._watch(), name="when-done")
        return self.state()

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def state(self) -> dict:
        left = None if self._until is None else max(0, round(self._until - self._clock()))
        return {"choice": self.choice, "seconds": left, "doing": DOING.get(self.choice)}

    # ------------------------------------------------------------ waiting
    def working(self) -> bool:
        """Something is still on its way (paused downloads are not: nobody is waiting for them)."""
        s = self.core.downloads.summary()
        slots = self.core.downloads.slots
        return bool(s["active"] or s["queued"] or slots.browser_running or slots.browser_waiting
                    or self.core.post.running_count() or any(not t.done() for t in self.core._import_tasks))

    def check(self) -> str | None:
        """Called every second. Returns the choice when its time has come."""
        now = self._clock()
        if self.choice == "nothing":
            return None
        if self.working():
            self._worked, self._idle_since, self._until = True, None, None
            return None
        if not self._worked or self.library.running_ids():
            self._idle_since = self._until = None
            return None
        if self._idle_since is None:
            self._idle_since = now
        if self._until is None:
            if now - self._idle_since < self.SETTLE:
                return None
            self._until = now + self.COUNTDOWN
            self.emit("notify", ("All downloads are done", f"The computer is {DOING[self.choice]} in a minute. You can "
                                                           "stop it in the app."))
        if now < self._until:
            return None
        return self.choice

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(1)
            try:
                due = self.check()
            except Exception:
                log.exception("when all is done: could not look")
                continue
            if due:
                self.choice, self._until = "nothing", None          # this once
                error = await asyncio.to_thread(self._act[due])
                if error:
                    log.warning("%s failed: %s", due, error)
                    self.emit("notify", ("The computer stays on", f"{CHOICES[due]} did not work: {error}"))
                return
