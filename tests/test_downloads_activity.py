"""The numbers on the Downloads page: counted, never made up. And why it is not faster, the order, "Start now"."""

import asyncio
import json
import time
import zipfile
from types import SimpleNamespace

import pytest

from conftest import random_bytes
from ezgd.downloads import queue_order
from ezgd.downloads.activity import MB, Activity, Situation, reason
from ezgd.downloads.models import DownloadStatus, DownloadTask
from ezgd.installation import archives
from test_manager import build, wait_for


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def seconds(a, clock, n, net=0, written=0, read=0, waited=0.0):
    for _ in range(n):
        a.received(net)
        a.wrote(written, waited)
        a.read(read)
        clock.t += 1.0
        a.tick()


def test_speeds_are_the_bytes_counted():
    c = Clock()
    a = Activity(clock=c)
    seconds(a, c, 3, net=10 * MB, written=9 * MB, read=2 * MB)
    assert a.speeds() == (10 * MB, 9 * MB, 2 * MB)
    seconds(a, c, 3)
    assert a.speeds() == (0, 0, 0)                          # nothing moves: nothing shown
    assert a.fastest == 10 * MB and a.average == 10 * MB    # the pause is not in the average
    assert len(a.history) == 6 and a.month_bytes == 30 * MB


def test_one_lucky_second_is_not_the_fastest():
    c = Clock()
    a = Activity(clock=c)
    seconds(a, c, 1, net=90 * MB)
    assert a.fastest == 0
    seconds(a, c, 5, net=3 * MB)
    assert a.fastest == pytest.approx(32 * MB)


def test_a_tick_too_soon_loses_nothing():
    c = Clock()
    a = Activity(clock=c)
    a.received(MB)
    c.t += 0.3
    assert a.tick() == 0.0 and not a.history
    a.received(MB)
    c.t += 0.7
    a.tick()
    assert a.history[-1][0] == 2 * MB


def test_the_month_is_kept_and_starts_anew(tmp_path):
    f, c, day = tmp_path / "u.json", Clock(), [time.strptime("2026-12-26", "%Y-%m-%d")]
    a = Activity(f, c, lambda: day[0])
    seconds(a, c, 2, net=5 * MB)
    a.save()
    b = Activity(f, c, lambda: day[0])
    assert b.month_bytes == 10 * MB and b.month_since == 26        # counted from the 26th, and it says so
    day[0] = time.strptime("2027-01-01", "%Y-%m-%d")
    seconds(b, c, 1, net=MB)
    assert b.month_bytes == MB and b.month_since == 1
    f.write_text("{broken")
    assert Activity(f, c, lambda: day[0]).month_bytes == 0
    f.write_text(json.dumps({"month": "2020-01", "bytes": 9, "since": 4}))
    old = Activity(f, c, lambda: day[0])
    assert old.month_bytes == 0 and old.month_since == 1


@pytest.mark.parametrize("s,kind", [
    (Situation(), None),
    (Situation(unpacking=1), "unpacking"),
    (Situation(active=1, net=20 * MB, fastest=20 * MB), None),
    (Situation(waits_until="01:00"), "hours"),
    (Situation(active=1, net=5 * MB, limit=5 * MB), "limit"),
    (Situation(active=1, net=5 * MB, limit=5 * MB, for_game=True), "game"),
    (Situation(active=1, net=1 * MB, limit=5 * MB, fastest=2 * MB), None),         # the limit is not what is slow
    (Situation(active=1, net=9 * MB, fastest=90 * MB, disk_wait=0.8, from_sites=1), "disk"),
    (Situation(active=1, net=2 * MB, fastest=40 * MB, from_sites=1), "slow"),
    (Situation(active=1, net=2 * MB, fastest=40 * MB), None),                      # only torrents, or just started
    (Situation(active=1, net=0.1 * MB, fastest=0.5 * MB, from_sites=1), None),     # never was fast: nothing to say
])
def test_reasons(s, kind):
    r = reason(s)
    assert (r and r["kind"]) == kind


def test_a_new_download_goes_last_and_moving_keeps_the_rest():
    t = [DownloadTask(kind="http", title=str(i), uri="", dest_dir="", id=i) for i in range(1, 5)]
    names = lambda: [x.id for x in queue_order.in_order(t)]                              # noqa: E731
    queue_order.move(t, t[3], 0)
    assert names() == [4, 1, 2, 3]
    queue_order.move(t, t[3], 2)
    assert names() == [1, 2, 4, 3]
    t.append(DownloadTask(kind="http", title="new", uri="", dest_dir="", id=5))
    assert names() == [1, 2, 4, 3, 5]
    queue_order.move(t, t[4], 99)
    assert names() == [1, 2, 4, 3, 5]


async def add(m, server, tmp_path, n, size=600_000, delay=0.01):
    for i in range(n):
        server.add(f"/f{i}", data=random_bytes(size, seed=i), chunk_delay=delay)
    return [(await m.add_http(server.url(f"/f{i}"), title=f"g{i}", dest_dir=str(tmp_path / "dl"),
                              filename=f"f{i}.bin"))["id"] for i in range(n)]


async def test_a_real_download_is_counted_byte_for_byte(db, settings, server, local_client, tmp_path):
    m, _ = build(db, settings, local_client)
    got = {"net": 0, "write": 0}
    a = m.activity
    for name, key in (("received", "net"), ("wrote", "write")):
        real = getattr(a, name)
        setattr(a, name, lambda n, *w, real=real, key=key: (got.__setitem__(key, got[key] + n), real(n, *w)))
    await m.start()
    try:
        await add(m, server, tmp_path, 2)
        await wait_for(lambda: all(t.status is DownloadStatus.COMPLETED for t in m.tasks.values()))
        assert got == {"net": 1_200_000, "write": 1_200_000}
        await wait_for(lambda: a.month_bytes == 1_200_000)
        assert m.overview()["fastest"] >= 0
    finally:
        await m.shutdown()


async def test_first_makes_room_and_the_order_survives_a_restart(db, settings, server, local_client, tmp_path):
    settings.set("max_concurrent_downloads", 1)
    m, _ = build(db, settings, local_client)
    await m.start()
    ids = await add(m, server, tmp_path, 3, size=3_000_000, delay=0.02)
    try:
        await wait_for(lambda: m.tasks[ids[0]].downloaded_bytes > 0)
        await m.first(ids[2])
        await wait_for(lambda: m.tasks[ids[2]].status is DownloadStatus.DOWNLOADING)
        assert m.tasks[ids[0]].status is DownloadStatus.QUEUED and m.order() == [ids[2], ids[0], ids[1]]
        await m.move(ids[1], 1)
        assert m.order() == [ids[2], ids[1], ids[0]]
    finally:
        await m.shutdown()
    again, _ = build(db, settings, local_client)
    for t in again.repo.all():
        again.tasks[t.id] = t
    assert again.order() == [ids[2], ids[1], ids[0]]


async def test_start_now_until_the_hours_come_round(db, settings, server, local_client, tmp_path):
    m, _ = build(db, settings, local_client)
    outside = [True]
    m.outside_hours = lambda now=None: outside[0]
    await m.start()
    try:
        ids = await add(m, server, tmp_path, 1, size=3_000_000, delay=0.02)
        await asyncio.sleep(0.2)
        assert m.tasks[ids[0]].status is DownloadStatus.QUEUED and m.overview()["reason"]["kind"] == "hours"
        await m.start_now()
        await wait_for(lambda: m.tasks[ids[0]].status is DownloadStatus.DOWNLOADING)
        assert m.summary()["waits_until"] is None
        await m.pause(ids[0])
        outside[0] = False
        assert not m.waits_for_hours()
        outside[0] = True
        assert m.waits_for_hours()                      # the next time it waits again
    finally:
        await m.shutdown()


def limits(**kw):
    return SimpleNamespace(settings=SimpleNamespace(**{"http_speed_limit_kbps": 0, "torrent_download_limit_kbps": 0,
                                                       "play_speed_limit_kbps": 0, **kw}))


@pytest.mark.parametrize("cfg,playing,want", [
    ({}, False, (0, False)),
    ({"http_speed_limit_kbps": 100}, False, (102400, False)),
    ({"play_speed_limit_kbps": 50}, False, (0, False)),
    ({"play_speed_limit_kbps": 50}, True, (51200, True)),
    ({"http_speed_limit_kbps": 20, "play_speed_limit_kbps": 50}, True, (20480, False)),
])
def test_which_limit_is_in_force(db, settings, local_client, cfg, playing, want):
    m, _ = build(db, settings, local_client)
    m.settings, m._playing = limits(**cfg), playing
    m.tasks[1] = DownloadTask(kind="http", title="", uri="", dest_dir="", id=1, status=DownloadStatus.DOWNLOADING)
    assert m._speed_limit() == want


@pytest.mark.parametrize("builtin", [False, True])
def test_unpacking_is_counted(tmp_path, monkeypatch, builtin):
    if builtin:
        monkeypatch.setattr(archives, "seven_zip", lambda: None)
    elif not archives.seven_zip():
        pytest.skip("no 7-Zip here")
    size = 60 * MB if not builtin else 5 * MB
    z = tmp_path / "g.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("game.bin", random_bytes(MB, seed=1) * (size // MB))
    a = Activity(clock=Clock())
    archives.extract(z, tmp_path / "out", meter=a)
    if builtin:
        assert a._written == size
    else:                       # (its process is asked while it runs: the very end may be missing)
        assert a._written <= size * 1.1 and a._read <= size * 1.1
