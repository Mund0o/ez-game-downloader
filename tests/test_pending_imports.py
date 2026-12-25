"""Finished in-app browser downloads the app was closed on are taken up on the next start (EZGD-SEGV-29A1AB)."""

import asyncio
import io
import json
import threading
import zipfile

import httpx
import pytest

from ezgd.catalog.models import Game
from ezgd.core import app_core
from ezgd.core.app_core import AppCore
from ezgd.library.models import LibraryStatus
from ezgd.library.pending_imports import PendingImports

GAME = Game("steamrip", "7", "Big Game", "https://steamrip.com/big-game/")
IN = (LibraryStatus.EXTRACTED, LibraryStatus.INSTALLED)


@pytest.fixture(autouse=True)
def _soon(monkeypatch):
    monkeypatch.setattr(AppCore, "RESUME_IMPORTS_AFTER", 0)


@pytest.fixture
def archive(tmp_path):
    p = tmp_path / "games" / "Big Game" / "Big.Game.zip"
    p.parent.mkdir(parents=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Big/Game.exe", b"MZ" + b"\0" * 5000)
    p.write_bytes(buf.getvalue())
    return p


async def start(app_paths, tmp_path, game=GAME):
    core = AppCore(app_paths, transport=httpx.MockTransport(lambda r: httpx.Response(404)), enable_torrents=False)
    core.events = []
    core.set_emitter(lambda n, p: core.events.append((n, p)))
    core.open_database()
    from ezgd.core.app_core import GameRepository
    GameRepository(core.db).save(game)
    await core.start()
    core.settings.set("install_dir", str(tmp_path / "games"))
    return core


async def until(cond, timeout=15):
    for _ in range(int(timeout / 0.05)):
        if cond():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("timed out")


def notes(core):
    return [p[0] for n, p in core.events if n == "notify"]


def note(app_paths, path, **extra):
    app_paths.data.mkdir(parents=True, exist_ok=True)
    f = app_paths.data / "pending_imports.json"
    f.write_text(json.dumps([{"path": str(path), "game_id": GAME.id, "entry_id": None, "at": 1.0, "tries": 0, **extra}]))
    return f


async def test_closed_while_the_file_was_checked_then_added_on_the_next_start(app_paths, tmp_path, archive, monkeypatch):
    game = Game("steamrip", "7", "Big Game", "https://steamrip.com/big-game/", extra={"sha256": "0" * 64})
    core = await start(app_paths, tmp_path, game)
    checking, go = threading.Event(), threading.Event()

    def slow(path, algo):                                        # a 67.7 GB file takes minutes
        checking.set()
        go.wait(10)
        return "0" * 64
    monkeypatch.setattr(app_core, "file_checksum", slow)
    core.pending_imports.add(archive, game.id)
    job = asyncio.create_task(core.import_browser_download(game.id, str(archive)))
    await until(checking.is_set)
    await core.shutdown()                                        # closed (or crashed) before it was in the Library
    go.set()
    await asyncio.gather(job, return_exceptions=True)
    assert [r["path"] for r in PendingImports(app_paths.data / "pending_imports.json").rows()] == [str(archive)]

    core = await start(app_paths, tmp_path, game)
    try:
        await until(lambda: [e.status in IN for e in core.library.all()] == [True])
        await until(lambda: not archive.exists())                # only the way in, like any in-app browser download
        assert core.pending_imports.rows() == []
        assert "Finished download found" in notes(core)
        assert next((tmp_path / "games").rglob("Game.exe"))
    finally:
        await core.shutdown()


async def test_an_entry_made_just_before_the_crash_is_used_not_doubled(app_paths, tmp_path, archive):
    core = await start(app_paths, tmp_path)
    core.library.import_folder(GAME.title, archive, GAME.id)
    core.pending_imports.add(archive, GAME.id)
    core.pending_imports._rows[str(archive)]["at"] = 1.0          # (the download finished before the entry was made)
    core.pending_imports._save()
    await core.shutdown()
    core = await start(app_paths, tmp_path)
    try:
        await until(lambda: core.pending_imports.rows() == [])
        assert [e.status in IN for e in core.library.all()] == [True]
    finally:
        await core.shutdown()


async def test_a_file_that_keeps_failing_is_left_alone_with_a_message(app_paths, tmp_path, archive):
    f = note(app_paths, archive, tries=PendingImports.TRIES)
    core = await start(app_paths, tmp_path)
    try:
        await until(lambda: "Finished download not added" in notes(core))
        assert core.library.all() == [] and archive.exists() and json.loads(f.read_text()) == []
    finally:
        await core.shutdown()


async def test_a_deleted_file_is_forgotten_and_a_refused_one_reported_once(app_paths, tmp_path, archive):
    note(app_paths, tmp_path / "gone.zip")
    core = await start(app_paths, tmp_path)
    await until(lambda: core.pending_imports.rows() == [])
    assert notes(core) == []
    await core.shutdown()
    note(app_paths, archive)
    core = await start(app_paths, tmp_path, Game("steamrip", "7", "Big Game", GAME.url, extra={"sha256": "f" * 64}))
    try:
        await until(lambda: "Adding a download failed" in notes(core))
        assert core.pending_imports.rows() == [] and core.library.all() == [] and archive.exists()
    finally:
        await core.shutdown()


def test_a_damaged_list_does_not_stop_the_app(tmp_path):
    f = tmp_path / "p.json"
    for bad in ("{", "null", '[1, {"path": 3}, {"path": "/x", "game_id": "a:1", "at": "soon", "tries": null}]'):
        f.write_text(bad)
        PendingImports(f).rows()
    assert PendingImports(f).rows()[0]["tries"] == 0
