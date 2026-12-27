"""When all is done: sleep or shut down — only when it is, once, and with a minute to stop it. (Nothing here ever
touches this computer: what would be done is replaced.)"""

import asyncio
from types import SimpleNamespace

import pytest

from ezgd.core.when_done import WhenDone
from standins import stand_in


class World:
    def __init__(self, tmp_path):
        self.t, self.active, self.unpacking, self.playing, self.did, self.said = 0.0, 1, 0, [], [], []
        self.core = stand_in(
            tmp_path, emit=lambda *a: self.said.append(a), _import_tasks=set(),
            downloads=SimpleNamespace(summary=lambda: {"active": self.active, "queued": 0},
                                      slots=SimpleNamespace(browser_running=0, browser_waiting=0)),
            post=SimpleNamespace(running_count=lambda: self.unpacking),
            library=SimpleNamespace(running_ids=lambda: self.playing))
        self.w = WhenDone(self.core, clock=lambda: self.t, act={k: lambda k=k: self.did.append(k) for k in
                                                                 ("sleep", "shutdown")})

    def run(self, seconds):
        for _ in range(int(seconds)):
            self.t += 1
            if due := self.w.check():
                return due
        return None


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("EZGD_POWER", "0")
    return World(tmp_path)


def test_after_the_last_byte_the_unpacking_and_a_minute(world):
    world.w.choice = "shutdown"
    assert world.run(300) is None
    world.active, world.unpacking = 0, 1
    assert world.run(300) is None
    world.unpacking = 0
    assert world.run(30) is None and world.w.state()["seconds"] in range(20, 60)
    assert any(a[0] == "notify" for a in world.said)
    assert world.run(60) == "shutdown"


def test_nothing_to_wait_for_is_not_done(world):
    world.active, world.w.choice = 0, "sleep"
    assert world.run(500) is None


def test_new_work_or_a_game_stops_the_countdown(world):
    world.w.choice = "sleep"
    world.run(2)
    world.active = 0
    world.run(20)
    assert world.w.state()["seconds"] is not None
    world.active = 1
    world.run(1)
    assert world.w.state()["seconds"] is None
    world.active, world.playing = 0, [4]
    assert world.run(500) is None and world.w.state()["seconds"] is None
    world.playing = []
    assert world.run(80) == "sleep"


async def test_it_is_done_once_and_can_be_stopped(world, monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr("ezgd.core.when_done.asyncio.sleep", lambda _s: tick())

    async def tick():
        world.t += 1
        await real(0)
    await world.w.choose("sleep")
    for _ in range(5):
        await real(0)
    world.active = 0
    for _ in range(40):
        await real(0)
    await world.w.choose("nothing")
    for _ in range(300):
        await real(0)
    assert world.did == []
    world.active = 1
    await world.w.choose("shutdown")
    for _ in range(9):
        await real(0)
    world.active = 0
    for _ in range(100):
        await real(0)
    await real(0.1)
    assert world.did == ["shutdown"] and world.w.choice == "nothing"
    with pytest.raises(ValueError):
        await world.w.choose("explode")
