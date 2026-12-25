"""New versions of installed games (ezgd/core/game_updates.py): when the app looks, what it downloads by itself, and
that a game is never harmed — saves first, never under a running game, never left "updating" for nothing."""

import asyncio
from pathlib import Path

import pytest

from ezgd.catalog.models import DownloadMethod, Game, MethodKind
from ezgd.library.models import LibraryStatus
from ezgd.sources.base import SourceError
from test_features_v2 import core, wait_for, zip_bytes  # noqa: F401 — the shared AppCore fixture
from test_v040 import UpdatingSite

TORRENT = DownloadMethod(MethodKind.TORRENT, "Torrent", "https://upd.example/t.torrent", supported=True)
DIRECT = DownloadMethod(MethodKind.DIRECT, "Mirror", "https://upd.example/g.zip", supported=True)
BROWSER = DownloadMethod(MethodKind.EXTERNAL, "Gofile", "https://gofile.io/x")
PART = DownloadMethod(MethodKind.DIRECT, "Mirror", "https://upd.example/g.part1.rar", supported=True,
                      file_name="Speedy.part1.rar")


@pytest.fixture
def site(core, monkeypatch):  # noqa: F811
    """A site with one torrent per game; downloads are only noted down."""
    s = UpdatingSite(core.fetcher, [TORRENT])
    core.registry.add_adapter(s)
    s.version, s.prepared, s.started, s.broken, s.running = "1.1.0", [], [], set(), set()

    async def prepare(game_id, idx):
        s.prepared.append(idx)
        if idx in s.broken:
            raise SourceError("this mirror is gone")
        return {"token": f"t{idx}", "size": 100}

    async def start(token, dest, **kw):
        s.started.append((token, dest, kw))
        return {"id": 99}
    monkeypatch.setattr(core, "prepare_download", prepare)
    monkeypatch.setattr(core, "start_prepared", start)
    monkeypatch.setattr(core.library, "is_running", lambda eid: eid in s.running)
    core.settings.set("auto_update_games", True)
    return s


def installed(core, tmp_path, title="Speedy", gid="1", version="1.0.0"):  # noqa: F811
    core.games.save(Game("upd", gid, title, f"https://upd.example/{gid}"))
    folder = tmp_path / "games" / title
    folder.mkdir(parents=True)
    e = core.library.import_folder(title, folder, f"upd:{gid}")
    e.status, e.release = LibraryStatus.INSTALLED, {"version": version}
    core.library.repo.update(e)
    return e.id


def said(core, word=""):  # noqa: F811
    return [p for n, p in core.events if n == "notify" and word in p[0] + p[1]]


async def test_a_running_game_is_not_updated(core, site, tmp_path):  # noqa: F811
    eid = installed(core, tmp_path)
    site.running.add(eid)
    with pytest.raises(SourceError, match="Quit the game"):
        await core.game_updates.begin(eid)
    await core.game_updates.check(eid)
    assert site.prepared == [] and not core.library.get(eid).release.get("updating")
    assert len(said(core, "because it is running")) == 1


async def test_the_next_mirror_when_one_is_gone(core, site, tmp_path):  # noqa: F811
    eid = installed(core, tmp_path)
    site.methods, site.broken = [BROWSER, DIRECT, PART, TORRENT], {3}
    await core.game_updates.check(eid)
    assert site.prepared == [3, 1]                                    # torrent first; no browser link, no single part
    assert [t for t, _d, _k in site.started] == ["t1"] and core.library.get(eid).release["updating"]


async def test_no_mirror_left_the_game_stays_as_it_was(core, site, tmp_path):  # noqa: F811
    eid = installed(core, tmp_path)
    site.broken = {0}
    await core.game_updates.check(eid)
    rel = core.library.get(eid).release
    assert not rel.get("updating") and "update_started_at" not in rel and rel["version"] == "1.0.0"
    assert len(said(core, "did not start (this mirror is gone)")) == 1
    await core.game_updates.check(eid)                                # this version was tried: not again and again
    assert site.prepared == [0]


async def test_only_parts_or_browser_links_are_left_to_the_player(core, site, tmp_path):  # noqa: F811
    eid = installed(core, tmp_path)
    site.methods = [BROWSER, PART]
    await core.game_updates.check(eid)
    assert site.prepared == [] and not core.library.get(eid).release.get("updating")
    assert len(said(core, "need a browser")) == 1


@pytest.mark.parametrize("one_folder", [True, False])
async def test_where_the_new_version_is_downloaded_to(core, site, tmp_path, one_folder):  # noqa: F811
    core.settings.set("downloads_in_game_folder", one_folder)
    await core.game_updates.check(installed(core, tmp_path))
    assert site.started[0][1] == str(tmp_path / "games" / "Speedy" if one_folder else tmp_path / "dl")
    assert site.started[0][2] == {"auto_extract": True}


async def test_told_once_per_version_when_not_automatic(core, site, tmp_path):  # noqa: F811
    core.settings.set("auto_update_games", False)
    eid = installed(core, tmp_path)
    for _ in range(3):
        r = await core.game_updates.check(eid)
    assert (r[0]["status"], r[0]["installed"], r[0]["latest"]) == ("update", "1.0.0", "1.1.0")
    assert len(said(core, "Update available")) == 1 and site.prepared == []
    site.version = "1.2.0"
    await core.game_updates.check(eid)
    assert len(said(core, "Update available")) == 2


async def test_one_game_failing_does_not_stop_the_others(core, site, tmp_path, monkeypatch):  # noqa: F811
    a, b, c = (installed(core, tmp_path, t, g) for t, g in (("Alpha", "1"), ("Beta", "2"), ("Gamma", "3")))
    real = core.registry.details

    async def details(g, *x, **k):
        if g.title == "Beta":
            raise OSError("no answer")
        return await real(g, *x, **k)
    monkeypatch.setattr(core.registry, "details", details)
    res = {r["title"]: r for r in await core.game_updates.check()}
    assert res["Beta"]["error"] == "no answer" and res["Alpha"]["status"] == res["Gamma"]["status"] == "update"
    assert len(site.started) == 2
    assert [bool(core.library.get(x).release.get("updating")) for x in (a, b, c)] == [True, False, True]


async def test_which_games_are_looked_at(core, site, tmp_path):  # noqa: F811
    eid = installed(core, tmp_path)
    e = core.library.get(eid)
    e.status = LibraryStatus.DOWNLOADED                                # not installed yet
    core.library.repo.update(e)
    assert await core.game_updates.check(eid) == []
    e.status = LibraryStatus.INSTALLED
    core.library.repo.update(e)
    core.settings.set("sources_enabled", {"upd": False})               # its site is switched off
    assert await core.game_updates.check(eid) == []
    core.settings.set("sources_enabled", {"upd": True})
    assert len(await core.game_updates.check(eid)) == 1


async def test_an_update_in_progress_is_kept_and_can_be_given_up(core, site, tmp_path):  # noqa: F811
    core.settings.set("auto_update_games", False)
    eid = installed(core, tmp_path)
    info = await core.game_updates.begin(eid)
    assert info["game_id"] == "upd:1" and info["installed"] == "1.0.0"
    since = core.library.get(eid).release["update_started_at"]
    await core.game_updates.check(eid)                                 # another look does not forget it
    assert core.library.get(eid).release["updating"] and core.library.get(eid).release["update_started_at"] == since
    await core.game_updates.cancel(eid)
    rel = core.library.get(eid).release
    assert not rel.get("updating") and "update_started_at" not in rel and rel["latest"] == "1.1.0"


async def test_a_game_without_a_page_cannot_be_updated(core, tmp_path):  # noqa: F811
    folder = tmp_path / "games" / "Own"
    folder.mkdir(parents=True)
    e = core.library.import_folder("Own", folder)
    with pytest.raises(SourceError, match="not linked"):
        await core.game_updates.begin(e.id)


@pytest.mark.parametrize("on", [True, False])
async def test_a_look_every_six_hours_when_switched_on(core, monkeypatch, on):  # noqa: F811
    core.settings.set("check_game_updates", on)
    naps, looks, real = [], [], asyncio.sleep

    monkeypatch.setattr(core.library, "all", lambda: looks.append(1) or [])

    me = asyncio.current_task()

    async def sleep(s):
        if asyncio.current_task() is not me:               # (the app's other background jobs sleep too)
            return await real(s)
        naps.append(s)
        if len(naps) > 2:
            raise asyncio.CancelledError
        await real(0)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await core.game_updates.run()
    monkeypatch.undo()
    assert naps == [180, 6 * 3600, 6 * 3600] and len(looks) == (2 if on else 0)


async def _unpacked(core, tmp_path):  # noqa: F811
    """Version 1.0.0, really unpacked by the app, and the archive of 1.1.0."""
    core.games.save(Game("fake", "1", "Hollow", "https://fake.example/hollow"))
    (tmp_path / "dl").mkdir(exist_ok=True)
    v1, v2 = tmp_path / "dl" / "Hollow.v1.0.0.zip", tmp_path / "dl" / "Hollow.v1.1.0.zip"
    v1.write_bytes(zip_bytes({"Hollow/Hollow.exe": b"MZ1", "Hollow/data.pak": b"old"}))
    v2.write_bytes(zip_bytes({"Hollow/Hollow.exe": b"MZ2", "Hollow/data.pak": b"new"}))
    eid = (await core.import_downloaded_file("fake:1", str(v1)))["entry_id"]
    await wait_for(lambda: (core.library.get(eid).release or {}).get("version") == "1.0.0"
                   and core.library.get(eid).status in (LibraryStatus.INSTALLED, LibraryStatus.EXTRACTED))
    info = await core.game_updates.begin(eid)
    return eid, v2, Path(info["dest"]) / "Hollow" / "data.pak"


async def test_saves_are_backed_up_before_a_file_is_touched(core, tmp_path):  # noqa: F811
    eid, v2, data = await _unpacked(core, tmp_path)
    seen = []
    core.post.before_update = lambda *a: seen.append((a, data.read_bytes()))
    await core.import_downloaded_file("fake:1", str(v2))
    await wait_for(lambda: core.library.get(eid).release.get("version") == "1.1.0")
    assert seen == [((eid, "before-update", False), b"old")] and data.read_bytes() == b"new"


async def test_no_backup_no_update(core, tmp_path):  # noqa: F811
    eid, v2, data = await _unpacked(core, tmp_path)

    def full(*_a):
        raise OSError("disk full")
    core.post.before_update = full
    await core.import_downloaded_file("fake:1", str(v2))
    await wait_for(lambda: said(core, "Save backup failed"))
    assert data.read_bytes() == b"old" and core.library.get(eid).release["version"] == "1.0.0"


async def test_a_download_that_cannot_start_does_not_leave_the_game_updating(core, site, tmp_path, monkeypatch):  # noqa: F811
    """It was marked as updating before; with a full disk it stayed that way for good and nobody was told."""
    async def full(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(core, "start_prepared", full)
    site.methods = [TORRENT, DIRECT]
    eid = installed(core, tmp_path)
    await core.game_updates.check(eid)
    assert site.prepared == [0, 1]                                     # the other mirror was tried too
    assert not core.library.get(eid).release.get("updating") and len(said(core, "disk full")) == 1


async def test_a_game_being_played_is_updated_when_it_ends(core, tmp_path, monkeypatch):  # noqa: F811
    """The download can take hours, and the game was unpacked over while somebody was playing it."""
    eid, v2, data = await _unpacked(core, tmp_path)
    running = {eid}
    monkeypatch.setattr(core.library, "is_running", lambda e: e in running)
    monkeypatch.setattr(core.post, "QUIT_CHECK", 0.02, raising=False)
    await core.import_downloaded_file("fake:1", str(v2))
    await wait_for(lambda: said(core, "when you quit"))
    await asyncio.sleep(0.2)
    assert data.read_bytes() == b"old" and len(said(core, "when you quit")) == 1
    assert core.library.get(eid).status is not LibraryStatus.EXTRACTING     # still shown as the game it is
    e = core.library.get(eid)
    e.playtime_seconds = 5000                                          # what the session changes meanwhile …
    core.library.repo.update(e)
    running.clear()
    await wait_for(lambda: core.library.get(eid).release.get("version") == "1.1.0")
    assert data.read_bytes() == b"new"
    assert core.library.get(eid).playtime_seconds == 5000              # … is not written over


async def test_closing_the_app_while_an_update_waits_keeps_it_for_the_next_start(core, tmp_path, monkeypatch):  # noqa: F811
    eid, v2, data = await _unpacked(core, tmp_path)
    monkeypatch.setattr(core.library, "is_running", lambda e: True)
    monkeypatch.setattr(core.post, "QUIT_CHECK", 0.02, raising=False)
    await core.import_downloaded_file("fake:1", str(v2))
    await wait_for(lambda: said(core, "when you quit"))
    core.post.stop_all()
    await wait_for(lambda: core.post.running_count() == 0)
    core.post.recover()                                                # (what the next start does)
    assert [(r["entry_id"], Path(r["archive"]).name) for r in core.post.resumable] == [(eid, v2.name)]
    assert data.read_bytes() == b"old" and core.library.get(eid).release["updating"]


async def test_a_game_removed_while_its_update_waits(core, tmp_path, monkeypatch):  # noqa: F811
    eid, v2, data = await _unpacked(core, tmp_path)
    running = {eid}
    monkeypatch.setattr(core.library, "is_running", lambda e: e in running)
    monkeypatch.setattr(core.post, "QUIT_CHECK", 0.02, raising=False)
    await core.import_downloaded_file("fake:1", str(v2))
    await wait_for(lambda: said(core, "when you quit"))
    core.library.repo.delete(eid)
    running.clear()
    await wait_for(lambda: core.post.running_count() == 0)
    assert data.read_bytes() == b"old" and core.library_repo.get(eid) is None
