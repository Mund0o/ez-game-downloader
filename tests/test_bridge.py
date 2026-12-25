"""The bridge between the window and the core: answers and events arrive in the order they were made.

Work that had finished by the time the window asked for its answer was delivered at once, inside ``call()`` — ahead of
events and answers already waiting. An older (empty) Library list replaced a newer one, "Fix my game" showed its
results before the tests they came from (2026-12-25; the tests that met it were taken for flaky ones)."""

import asyncio
import threading
import time

import pytest

from ezgd.ui.bridge import Bridge, CoreThread


class Core:
    def set_emitter(self, emit):
        self.emit = emit


@pytest.fixture
def bridge(qtbot):
    thread = CoreThread()
    thread.start()
    yield Bridge(thread, Core())
    thread.stop()


def finished_first(bridge, monkeypatch):
    """Every call has finished before the window goes on (what a busy computer does now and then)."""
    submit = bridge.thread.submit

    def wait(coro):
        fut = submit(coro)
        fut.exception(5)
        return fut
    monkeypatch.setattr(bridge.thread, "submit", wait)


def test_an_answer_never_overtakes_what_came_before_it(bridge, qtbot, monkeypatch):
    finished_first(bridge, monkeypatch)
    seen = []
    bridge.event.connect(lambda name, _p: seen.append(name))

    async def work():
        bridge.core.emit("step 1", None)
        bridge.core.emit("step 2", None)
        return "done"
    bridge.call(work(), seen.append)
    assert seen == []                                      # never inside call() itself
    qtbot.waitUntil(lambda: len(seen) == 3, timeout=5000)
    assert seen == ["step 1", "step 2", "done"]


def test_failures_wait_their_turn_too(bridge, qtbot, monkeypatch):
    finished_first(bridge, monkeypatch)
    seen = []

    async def fail():
        raise ValueError("no")
    bridge.call(fail(), None, lambda e: seen.append(str(e)))
    assert seen == [] and bridge.busy == 1
    qtbot.waitUntil(lambda: seen == ["no"], timeout=5000)
    assert bridge.busy == 0


@pytest.mark.parametrize("ask", ["library_entries", "wishlist"])
def test_an_older_list_never_replaces_a_newer_one(ask, app_paths, monkeypatch):
    """The first look takes long, the second is quick: they are still answered in the order asked."""
    from ezgd.core.app_core import AppCore
    core = AppCore(app_paths, enable_torrents=False)
    answers, first = [], threading.Event()

    def look(*_a):
        n = len(looks)
        looks.append(n)
        if n == 0:
            first.set()
            time.sleep(0.3)
        return []
    looks = []

    class Repo:
        all = staticmethod(look)

    class Library:
        repo, all = Repo, staticmethod(look)
    core.library, core.wishlist_repo = Library, type("W", (), {"all": staticmethod(lambda: [])})

    async def one(n):
        await getattr(core, ask)()
        answers.append(n)

    async def both():
        a = asyncio.create_task(one("older"))
        await asyncio.to_thread(first.wait, 5)
        await asyncio.gather(a, one("newer"))
    asyncio.run(both())
    assert answers == ["older", "newer"]
