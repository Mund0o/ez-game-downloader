"""Multi-part downloads: what the archives themselves say, waiting for every part, and one shared download limit."""

import asyncio
import io
import struct
import zipfile
import zlib

import httpx
import py7zr
import pytest

from conftest import random_bytes
from ezgd.catalog.models import DownloadMethod, Game, MethodKind
from ezgd.core.app_core import AppCore
from ezgd.sources.base import SourceError
from ezgd.downloads.models import DownloadKind, DownloadStatus, DownloadTask
from ezgd.installation import archives as ar
from ezgd.installation.volumes import plain_part_name, set_status, volume_info, volume_of
from ezgd.library.models import LibraryStatus
from test_manager import build, wait_for

IN = (LibraryStatus.EXTRACTED, LibraryStatus.INSTALLED)
DATA = b"MZ" + bytes(range(256)) * 300


# ------------------------------------------------------------------ real archives, by hand
def _v(n: int) -> bytes:
    out = bytearray()
    while True:
        out.append(n & 0x7F | (0x80 if n > 0x7F else 0))
        n >>= 7
        if not n:
            return bytes(out)


def _block(body: bytes) -> bytes:
    sized = _v(len(body)) + body
    return struct.pack("<I", zlib.crc32(sized)) + sized


def rar5(data: bytes, n: int, name: bytes = b"Game/Game.exe") -> list[bytes]:
    """``data`` stored in ``n`` RAR 5 volumes."""
    size = -(-len(data) // n)
    out = []
    for i in range(n):
        piece, last = data[i * size:(i + 1) * size], i == n - 1
        main = _v(1) + _v(0) + (_v(1 | 2) + _v(i) if i else _v(1))
        file = _v(2) + _v(2 | (8 if i else 0) | (0 if last else 16)) + _v(len(piece)) + _v(4) + _v(len(data)) + \
            _v(0o100644) + struct.pack("<I", zlib.crc32(data if last else piece)) + _v(0) + _v(1) + \
            _v(len(name)) + name
        out.append(b"Rar!\x1a\x07\x01\x00" + _block(main) + _block(file) + piece +
                   _block(_v(5) + _v(4) + _v(0 if last else 1)))
    return out


def spanned_zip(data: bytes, cut: int) -> tuple[bytes, bytes]:
    """(Game.z01, Game.zip): one zip over two files, as WinZip writes it."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("Game/Game.exe", data)
    whole = b"PK\x07\x08" + buf.getvalue()
    end = whole.rindex(b"PK\x05\x06")
    at = whole.index(b"PK\x01\x02")
    whole = bytearray(whole)
    struct.pack_into("<I", whole, at + 42, 4)                              # local header: on disk 0, after the marker
    struct.pack_into("<HHHHII", whole, end + 4, 1, 1, 1, 1, end - at, at - cut)
    return bytes(whole[:cut]), bytes(whole[cut:])


@pytest.mark.parametrize("names", [["G.part1.rar", "G.part2.rar", "G.part3.rar"], ["G.rar", "G.r00", "G.r01"],
                                   ["G_part1.rar", "G_part2.rar", "G_part3.rar"]])
def test_rar_volumes_say_where_the_set_ends(tmp_path, names):
    vols = rar5(DATA, 3)
    assert len({len(v) for v in vols}) <= 2
    for name, data in zip(names, vols):
        assert not (tmp_path / names[0]).exists() or not set_status(tmp_path, key).complete
        (tmp_path / name).write_bytes(data)
        key = volume_of(tmp_path / names[0]).set_key                       # known from the first part alone
    st = set_status(tmp_path, key, expected=7)                               # (a page listing another release)
    assert st.complete and st.summary == "all 3 parts downloaded"
    assert not set_status(tmp_path, key, arriving=[names[1]]).complete       # one of them is being downloaded again
    assert ar.find_archives(tmp_path) == [tmp_path / names[0]]
    if ar.find_rar_tool():
        ar.extract(tmp_path / names[0], tmp_path / "out")
        assert (tmp_path / "out/Game/Game.exe").read_bytes() == DATA


def test_a_shorter_part_is_not_the_end_when_the_archive_says_more_follows(tmp_path):
    vols = rar5(DATA, 4)
    for i in (1, 2):
        (tmp_path / f"G.part{i}.rar").write_bytes(vols[i - 1])
    (tmp_path / "G.part2.rar").write_bytes(vols[1][:30] + vols[1][-8:])      # smaller than the first
    st = set_status(tmp_path, "g|partrar", expected=2)
    assert not st.complete and st.more and st.unusable


def test_a_whole_archive_named_like_a_part_waits_for_nothing(tmp_path):
    p = tmp_path / "The.Last.of.Us.Part2.rar"
    one = rar5(DATA, 1)[0].replace(_block(_v(1) + _v(0) + _v(1)), _block(_v(1) + _v(0) + _v(0)))
    p.write_bytes(one)
    assert volume_info(p.name) is not None and volume_of(p) is None and ar.find_archives(tmp_path) == [p]


def test_7z_parts_are_counted_from_the_header(tmp_path):
    whole = tmp_path / "w.7z"
    with py7zr.SevenZipFile(whole, "w") as z:
        z.writestr(random_bytes(9000, seed=1), "Game/Game.exe")
    data = whole.read_bytes()
    size = -(-len(data) // 3)
    for i in range(3):
        assert not set_status(tmp_path, "g.7z|split").complete
        (tmp_path / f"G.7z.00{i + 1}").write_bytes(data[i * size:(i + 1) * size])
    assert set_status(tmp_path, "g.7z|split").complete


@pytest.mark.skipif(not ar.seven_zip(), reason="needs 7-Zip")
def test_spanned_zip_is_one_set(tmp_path):
    z01, end = spanned_zip(DATA, 40_000)
    (tmp_path / "G.zip").write_bytes(end)                                     # its last part came in first
    key = volume_of(tmp_path / "G.zip").set_key
    assert not set_status(tmp_path, key).complete
    (tmp_path / "G.z01").write_bytes(z01)
    assert set_status(tmp_path, key).complete and volume_info("G.z01").set_key == key
    assert ar.find_archives(tmp_path) == [tmp_path / "G.zip"]
    ar.extract(tmp_path / "G.zip", tmp_path / "out")
    assert (tmp_path / "out/Game/Game.exe").read_bytes() == DATA


def test_copies_get_their_part_name_back():
    assert plain_part_name("G.part2 (1).rar") == "G.part2.rar"
    assert plain_part_name("G.7z (2).003") == "G.7z.003"
    for same in ("G (1).rar", "G.part2.rar", "G (2).part1.rar", "G (1).zip"):
        assert plain_part_name(same) == same


# ------------------------------------------------------------------ in the app
@pytest.fixture
async def core(app_paths, tmp_path, monkeypatch):
    monkeypatch.setattr(AppCore, "RESUME_IMPORTS_AFTER", 0)
    c = AppCore(app_paths, transport=httpx.MockTransport(lambda r: httpx.Response(404)), enable_torrents=False)
    c.set_emitter(lambda *a: None)
    await c.start()
    c.settings.set("install_dir", str(tmp_path / "games"))
    c.settings.set("download_dir", str(tmp_path / "dl"))
    c.settings.set("check_new_games", False)
    yield c
    await c.shutdown()


GAME = Game("steamrip", "5", "Parts Game", "https://steamrip.com/parts/")


def _entry(core):
    [e] = [e for e in core.library.all() if e.game_id == GAME.id]
    return e


async def test_nothing_uses_the_game_before_every_part_is_in(core, tmp_path):
    """Diagnose, Play, repairs and Extract on a half-downloaded game: refused, naming what is missing."""
    core.games.save(GAME)
    folder = tmp_path / "games" / "Parts Game"
    folder.mkdir(parents=True)
    vols = rar5(DATA, 3)
    for i in (2, 0):
        p = folder / f"G.part{i + 1}.rar"
        p.write_bytes(vols[i])
        await core.import_browser_download(GAME.id, str(p))
    await wait_for(lambda: _entry(core).setup.get("state") == "waiting_parts"
                   and "missing part 2" in _entry(core).setup["text"])
    e = _entry(core)
    for use in (lambda: core.fixing.diagnose_game(e.id), lambda: core.fixing.fix_my_game(e.id), lambda: core.fixing.investigate(e.id),
                lambda: core.fixing.run_trials(e.id, []), lambda: core.library_call("launch", e.id, True),
                lambda: core.library_call("diagnose", e.id), lambda: core.fixing.apply_fix(e.id, "proton", "x"),
                lambda: core.extract_entry(e.id, str(folder / "G.part1.rar"))):
        with pytest.raises(SourceError, match="part"):
            await use()
    assert await core.play.check_new_game(e.id) is None
    p = folder / "G.part2 (1).rar"                                           # (the browser's name for it)
    p.write_bytes(vols[1])
    await core.import_browser_download(GAME.id, str(p))
    await wait_for(lambda: _entry(core).status in IN)
    e = _entry(core)
    assert not e.setup
    assert [f.read_bytes() for f in (tmp_path / "games").rglob("Game.exe")] == [DATA]
    assert not list(folder.glob("*.rar"))                                    # all three were only the way in
    assert core.post.missing_parts(e) is None and core.pending_imports.rows() == []


async def test_parts_in_two_folders_are_put_together(core, tmp_path):
    core.games.save(GAME)
    a, b = tmp_path / "games" / "Parts Game", tmp_path / "dl"
    for d in (a, b):
        d.mkdir(parents=True, exist_ok=True)
    vols = rar5(DATA, 2)
    for i, d in enumerate((a, b)):
        p = d / f"G.part{i + 1}.rar"
        p.write_bytes(vols[i])
        await core.post.on_download_completed(DownloadTask(
            kind="http", uri=f"https://x/{i}", title=GAME.title, dest_dir=str(d), filename=p.name, game_id=GAME.id), p)
    assert _entry(core).status in IN and list((tmp_path / "games").rglob("Game.exe"))


async def test_a_whole_set_waits_for_a_part_still_downloading_and_goes_on_when_that_is_cancelled(core, tmp_path):
    core.games.save(GAME)
    core.downloads.outside_hours = lambda now=None: True                      # (nothing starts by itself here)
    folder = tmp_path / "games" / "Parts Game"
    folder.mkdir(parents=True)
    task = DownloadTask(kind=DownloadKind.HTTP, uri="https://x/2", title=GAME.title, dest_dir=str(folder),
                        filename="G.part2.rar", game_id=GAME.id)
    core.downloads._register(task)
    for i, v in enumerate(rar5(DATA, 2)):
        p = folder / f"G.part{i + 1}.rar"
        p.write_bytes(v)
        await core.import_browser_download(GAME.id, str(p))
    await asyncio.sleep(0.3)
    assert _entry(core).status is LibraryStatus.DOWNLOADED
    await core.downloads.cancel(task.id)
    await wait_for(lambda: _entry(core).status in IN)


# ------------------------------------------------------------------ the limit
async def _three(db, settings, server, client, tmp_path, limit):
    settings.set("max_concurrent_downloads", limit)
    m, _ev = build(db, settings, client)
    settings.subscribe(m.apply_settings)
    await m.start()
    ids, res = [], []
    for i in range(3):
        res.append(server.add(f"/p{i}", data=random_bytes(600_000, seed=i), chunk_delay=0.03, etag=f'"{i}"'))
        ids.append((await m.add_http(server.url(f"/p{i}"), title=f"p{i}", dest_dir=str(tmp_path),
                                     filename=f"p{i}.bin"))["id"])
    return m, ids, res


async def test_lowering_the_limit_puts_running_downloads_back(db, settings, server, local_client, tmp_path):
    m, ids, res = await _three(db, settings, server, local_client, tmp_path, 3)
    try:
        await wait_for(lambda: all(m.tasks[i].downloaded_bytes > 30_000 for i in ids))
        settings.set("max_concurrent_downloads", 1)
        await wait_for(lambda: m._active_count() == 1, 3)
        assert m.tasks[ids[0]].status is DownloadStatus.DOWNLOADING           # the first goes on, the others wait
        most = 0
        while any(m.tasks[i].status is not DownloadStatus.COMPLETED for i in ids):
            most = max(most, m._active_count(), len(m._jobs) if most else 1)
            await asyncio.sleep(0.02)
        assert most == 1
        for i in range(3):
            assert (tmp_path / f"p{i}.bin").read_bytes() == random_bytes(600_000, seed=i)
        assert [bool(r.range_requests) for r in res] == [False, True, True]   # continued, not started over
    finally:
        await m.shutdown()


async def test_browser_downloads_take_their_share_of_the_limit(db, settings, server, local_client, tmp_path):
    m, ids, _res = await _three(db, settings, server, local_client, tmp_path, 2)
    try:
        await wait_for(lambda: m._active_count() == 2)
        with m.slots.lock:
            m.slots.browser_waiting = 1
        await wait_for(lambda: any(m.tasks[i].status is DownloadStatus.COMPLETED for i in ids))
        await asyncio.sleep(0.2)
        assert m._active_count() <= 1                                        # the free place is the browser's
        with m.slots.lock:
            m.slots.browser_waiting, m.slots.browser_running = 0, 2
        await wait_for(lambda: m._active_count() == 0)
        await asyncio.sleep(1.2)
        assert m._active_count() == 0 and m.slots.queue_running == 0
        with m.slots.lock:
            m.slots.browser_running = 0
        await wait_for(lambda: all(m.tasks[i].status is DownloadStatus.COMPLETED for i in ids))
    finally:
        await m.shutdown()
