"""Uninstall: everything the app put on disk for a game, never anything outside its folders or shared."""

import httpx
import pytest

from ezgd.catalog.models import Game
from ezgd.core.app_core import AppCore
from ezgd.platform import steam


@pytest.fixture
async def core(app_paths, tmp_path):
    c = AppCore(app_paths, transport=httpx.MockTransport(lambda r: httpx.Response(404)), enable_torrents=False)
    c.set_emitter(lambda *a: None)
    await c.start()
    c.settings.set("download_dir", str(tmp_path / "dl"))
    c.settings.set("install_dir", str(tmp_path / "games"))
    yield c
    await c.shutdown()


def _game_on_disk(core, tmp_path, title="Big Game"):
    dl, games = tmp_path / "dl", tmp_path / "games" / title
    (games / "bin").mkdir(parents=True)
    (games / "bin" / "game.exe").write_bytes(b"MZ" + b"\0" * 5000)
    dl.mkdir(exist_ok=True)
    parts = []
    for i in (1, 2, 3):
        p = dl / f"Big.Game-OFME.part{i}.rar"
        p.write_bytes(b"R" * (1000 if i < 3 else 400))
        parts.append(p)
    (dl / "Other.Game.part1.rar").write_bytes(b"other set")             # someone else's download
    g = Game("onlinefix", "1", title, "https://online-fix.me/games/x/1-big.html")
    core.games.save(g)
    e = core.library.import_folder(title, games, g.id)
    e.download_path = str(parts[0])
    core.library.repo.update(e)
    prefix = core.library.prefix_dir(e.id) / "pfx" / "drive_c" / "users" / "steamuser" / "Saves"
    prefix.mkdir(parents=True)
    (prefix / "save.dat").write_bytes(b"S" * 300)
    (core.paths.logs / f"game-{e.id}.log").write_text("log")
    return e, games, parts


async def test_uninstall_everything(core, tmp_path):
    e, games, parts = _game_on_disk(core, tmp_path)
    plan = await core.uninstall_plan(e.id)
    by = {i["key"]: i for i in plan["items"]}
    assert set(by) == {"files", "downloads", "prefix"}
    assert {r["path"] for r in by["downloads"]["paths"]} == {str(p) for p in parts}   # all parts, not others
    assert by["files"]["size"] >= 5002 and by["prefix"]["size"] >= 300 and all(i["default"] for i in by.values())
    r = await core.uninstall_game(e.id, ["files", "downloads", "prefix"])
    assert not games.exists() and not any(p.exists() for p in parts)
    assert not core.library.prefix_dir(e.id).exists()
    assert not (core.paths.logs / f"game-{e.id}.log").exists()
    assert (tmp_path / "dl" / "Other.Game.part1.rar").exists()
    assert core.library.repo.get(e.id) is None and r["freed"] >= 5002 + 2400 + 300 and not r["kept"]


async def test_uninstall_keeps_saves_when_unticked_and_never_touches_outside_or_shared(core, tmp_path):
    e, games, parts = _game_on_disk(core, tmp_path)
    outside = tmp_path / "elsewhere" / "Game"
    outside.mkdir(parents=True)
    (outside / "game.exe").write_bytes(b"MZ")
    e2 = core.library.import_folder("Outside Game", outside)
    shared = core.library.import_folder("Same Folder", games)          # a duplicate pointing at the same files
    plan = {i["key"]: i for i in (await core.uninstall_plan(e2.id))["items"]}
    assert not plan["files"]["paths"][0]["ok"] and "outside" in plan["files"]["paths"][0]["why"]
    r = await core.uninstall_game(e2.id, ["files"])
    assert outside.exists() and r["kept"] and core.library.repo.get(e2.id) is None
    plan = {i["key"]: i for i in (await core.uninstall_plan(e.id))["items"]}
    assert not plan["files"]["paths"][0]["ok"] and "“Same Folder” in your Library" in plan["files"]["paths"][0]["why"]
    await core.uninstall_game(e.id, ["files", "downloads"])           # prefix (saves) not ticked
    assert games.exists()                                              # still used by "Same Folder"
    assert core.library.prefix_dir(e.id).exists() and not any(p.exists() for p in parts)
    assert core.library.repo.get(shared.id) is not None


async def test_the_game_kept_inside_its_download_folder_is_not_deleted_with_the_archives(core, tmp_path):
    # extracted next to the download (or into a chosen folder): the download folder holds the game — ticking only
    # "Downloaded archives" deleted the game the user had chosen to keep
    dl = tmp_path / "dl" / "Big.Game-OFME"
    game = dl / "Big Game"
    game.mkdir(parents=True)
    (game / "game.exe").write_bytes(b"MZ" + b"\0" * 100)
    (dl / "Big.Game-OFME.zip").write_bytes(b"PK" + b"\0" * 100)
    e = core.library.import_folder("Big Game", game)
    e.download_path = str(dl)
    core.library.repo.update(e)
    plan = {i["key"]: i for i in (await core.uninstall_plan(e.id))["items"]}
    assert plan["downloads"]["paths"][0]["ok"]                 # with the game files ticked too, it may all go
    r = await core.uninstall_game(e.id, ["downloads"])
    assert (game / "game.exe").exists() and "inside it" in r["kept"][0]["why"]


async def test_uninstall_refuses_while_running(core, tmp_path, monkeypatch):
    e, games, _ = _game_on_disk(core, tmp_path)
    monkeypatch.setattr(core.library, "is_running", lambda entry_id: True)
    assert (await core.uninstall_plan(e.id))["running"] is True
    with pytest.raises(Exception, match="Stop the game"):
        await core.uninstall_game(e.id, ["files"])
    assert games.exists()


def test_remove_steam_shortcut(tmp_path, monkeypatch):
    monkeypatch.setattr(steam, "is_steam_running", lambda: False)      # Steam's files are only changed while closed
    root = tmp_path / "Steam"
    (root / "userdata" / "123" / "config").mkdir(parents=True)
    exe = tmp_path / "g" / "game.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"MZ")
    a = steam.add_shortcut(root, "123", name="Game A", exe=exe, start_dir=exe.parent)
    b = steam.add_shortcut(root, "123", name="Game B", exe=tmp_path / "g" / "b.exe", start_dir=exe.parent)
    assert steam.remove_shortcut(root, a) == ["123"]
    data = steam.vdf.binary_loads((root / "userdata" / "123" / "config" / "shortcuts.vdf").read_bytes())
    names = [v["AppName"] for v in data["shortcuts"].values()]
    assert names == ["Game B"] and b
    assert list((root / "userdata" / "123" / "config").glob("shortcuts.vdf.ezgd-backup-*"))
    assert steam.remove_shortcut(root, a) == []                       # already gone: nothing changes


async def test_failed_delete_keeps_the_game_and_says_why(core, tmp_path):
    import os
    from ezgd.core.app_core import UninstallIncomplete
    e, games, parts = _game_on_disk(core, tmp_path)
    locked = games / "bin"
    os.chmod(locked, 0o500)                                            # files inside cannot be removed
    try:
        with pytest.raises(UninstallIncomplete) as exc:
            await core.uninstall_game(e.id, ["files", "downloads"])
        assert exc.value.failed and "permission denied" in exc.value.failed[0]["why"]
        assert games.exists() and core.library.repo.get(e.id) is not None        # kept for a retry
        assert "Uninstall incomplete" in core.library.repo.get(e.id).notes
    finally:
        os.chmod(locked, 0o700)
    r = await core.uninstall_game(e.id, ["files", "downloads"])          # retry after fixing it
    assert not games.exists() and core.library.repo.get(e.id) is None and r["freed"] > 0


async def test_leftover_folders(core, tmp_path):
    e, games, parts = _game_on_disk(core, tmp_path)                     # in use: folder + all 3 parts
    old = tmp_path / "games" / "Removed Long Ago"
    (old / "bin").mkdir(parents=True)
    (old / "bin" / "game.exe").write_bytes(b"MZ" + b"\0" * 1000)
    core.created_paths.add(old, "install")                              # the app made it
    stray = tmp_path / "dl" / "Removed.Long.Ago-OFME.rar"              # older download, no record: by its name
    stray.write_bytes(b"R" * 500)
    named = tmp_path / "games" / "Peak Climber.v2.1"                    # a catalog title + version
    named.mkdir()
    core.games.save(Game("onlinefix", "77", "Peak Climber", "https://online-fix.me/games/x/77.html"))
    engine = tmp_path / "games" / "UnrealEngine-6"                      # the user's own program: never offered
    (engine / "Engine").mkdir(parents=True)
    (engine / "Engine" / "UE.exe").write_bytes(b"MZ")
    rows = {r["path"]: r for r in await core.find_leftovers()}
    assert rows[str(old)]["default"] is True and rows[str(old)]["why"] == "created by the app"
    assert rows[str(stray)]["default"] is False and "OFME" in rows[str(stray)]["why"]
    assert rows[str(named)]["default"] is False and "Peak Climber" in rows[str(named)]["why"]
    assert str(engine) not in rows and str(games) not in rows and not any(str(p) in rows for p in parts)
    r = await core.delete_leftovers([str(old), str(games)])             # the second one is in use: refused
    assert r["deleted"] == [str(old)] and not old.exists() and games.exists()
    assert r["failed"][0]["path"] == str(games)


async def test_a_never_started_game_uninstalls_with_save_backup_ticked(core, tmp_path):
    """No saves to back up (the game was never started — its prefix has no users folder): the uninstall goes ahead
    whether "back up my saves" is ticked or not (it used to refuse: "your saves could not be backed up")."""
    games = tmp_path / "games" / "Never Played"
    games.mkdir(parents=True)
    (games / "game.exe").write_bytes(b"MZ" + b"\0" * 100)
    e = core.library.import_folder("Never Played", games, None)
    core.library.prefix_dir(e.id).mkdir(parents=True)                  # made, but the game never ran
    plan = {i["key"] for i in (await core.uninstall_plan(e.id))["items"]}
    assert "prefix" in plan                                           # (what used to need the backup)
    r = await core.uninstall_game(e.id, sorted(plan), backup_saves=True)
    assert not games.exists() and core.library.repo.get(e.id) is None and not r["kept"]


async def test_a_folder_around_or_inside_another_games_folder_is_kept(core, tmp_path):
    """Uninstalling a game whose folder holds another game's folder deleted that game too (only a game *inside*
    was looked for); Remove + "delete files" did not look at other games at all."""
    outer = tmp_path / "games" / "Pack"
    inner = outer / "Extra"
    inner.mkdir(parents=True)
    (inner / "extra.exe").write_bytes(b"MZ")
    (outer / "main.exe").write_bytes(b"MZ")
    a = core.library.import_folder("Extra Game", inner)
    b = core.library.import_folder("Pack Game", outer)
    for game, other in ((b, "Extra Game"), (a, "Pack Game")):     # around it, and inside it
        plan = {i["key"]: i for i in (await core.uninstall_plan(game.id))["items"]}
        row = plan["files"]["paths"][0]
        assert not row["ok"] and f"“{other}”" in row["why"]
    from ezgd.library.manager import LibraryError
    with pytest.raises(LibraryError, match="Extra Game"):
        core.library.remove(b.id, delete_files=True)
    assert (inner / "extra.exe").exists() and core.library.repo.get(b.id) is not None
    core.library.remove(a.id, delete_files=False)                  # the other entry gone: now it may go
    assert core.library.remove(b.id, delete_files=True) == [str(outer)] and not outer.exists()


async def test_a_repack_waiting_for_its_installer_is_not_a_leftover(core, tmp_path):
    games = tmp_path / "games"
    repack = games / "Some Game [FitGirl Repack]"
    repack.mkdir(parents=True)
    (repack / "setup.exe").write_bytes(b"MZ")
    core.created_paths.add(repack, "extract")                   # the app made it: would be pre-ticked
    assert str(repack) in {r["path"] for r in await core.find_leftovers()}
    from ezgd.library.models import LibraryEntry, LibraryStatus
    core.library.repo.insert(LibraryEntry(title="Some Game", status=LibraryStatus.DOWNLOADED,
                                          setup={"state": "pending", "root": str(repack),
                                                 "target": str(games / "Some Game")}))
    assert str(repack) not in {r["path"] for r in await core.find_leftovers()}


def test_save_restore_never_follows_a_symlink_out_of_the_prefix(tmp_path):
    """A folder in the prefix that is a symlink to somewhere else (Wine can link Documents to the real home), with
    deeper folders not made yet: restoring must not create them — and write the file — out there."""
    import os
    import zipfile
    from ezgd.library import saves
    prefix = tmp_path / "pfx-game"
    user = prefix / "pfx" / "drive_c" / "users" / "steamuser"
    user.mkdir(parents=True)
    outside = tmp_path / "home-documents"
    outside.mkdir()
    os.symlink(outside, user / "Documents")
    z = tmp_path / "b.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("steamuser/Documents/New Game/Saves/slot1.sav", b"evil")
        zf.writestr("steamuser/AppData/Roaming/Game/ok.sav", b"fine")
    assert saves.restore(z, prefix) == 1
    assert not (outside / "New Game").exists()
    assert (user / "AppData" / "Roaming" / "Game" / "ok.sav").read_bytes() == b"fine"


async def test_deleting_a_downloads_files_never_deletes_a_game_installed_in_it(core, tmp_path, monkeypatch):
    from ezgd.downloads.manager import DownloadCommandError
    torrent = tmp_path / "dl" / "Some.Game-FitGirl.Repack"
    (torrent / "Game").mkdir(parents=True)
    (torrent / "Game" / "game.exe").write_bytes(b"MZ")
    removed = []

    async def remove(task_id, delete_files=False):
        removed.append((task_id, delete_files))
        return []
    monkeypatch.setattr(core.downloads, "content_path", lambda task_id: torrent)
    monkeypatch.setattr(core.downloads, "remove", remove)
    e = core.library.import_folder("Some Game", torrent / "Game")      # installed inside the torrent's folder
    with pytest.raises(DownloadCommandError, match="Some Game"):
        await core.download_command("remove", 7, True)
    await core.download_command("remove", 7, False)                     # the list entry alone: fine
    core.library.remove(e.id)
    await core.download_command("remove", 7, True)                      # no game in it any more
    assert removed == [(7, False), (7, True)]


async def test_uninstall_during_install_keeps_everything(core, tmp_path):
    from ezgd.library.models import LibraryStatus
    from ezgd.core.app_core import SourceError
    e, games, parts = _game_on_disk(core, tmp_path)
    e.status = LibraryStatus.EXTRACTING
    core.library.repo.update(e)
    with pytest.raises(SourceError, match="installation"):
        await core.uninstall_game(e.id, ["downloads", "files"])
    assert games.is_dir() and all(p.exists() for p in parts) and core.library.get(e.id)


async def test_update_backup_failure_preserves_existing_files(core, tmp_path, monkeypatch):
    import zipfile
    e, games, _ = _game_on_disk(core, tmp_path)
    archive = tmp_path / "Game.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("bin/game.exe", b"new")
    e.release = {"updating": True}
    old = (games / "bin/game.exe").read_bytes()

    def disk_full(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("ezgd.library.saves.backup", disk_full)
    assert not await core.post.extract(e, archive, games, delete_archive=True)
    assert (games / "bin/game.exe").read_bytes() == old and archive.exists()
    assert core.post.running_count() == 0
