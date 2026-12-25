"""The app's own updates, step by step: found → downloaded → waits for the restart → handed over (app_updates.py).
The files themselves (signatures, unpacking, the swap) are tested with selfupdate in test_features_v2.py."""

import asyncio
import json

import pytest

from ezgd.core import selfupdate
from ezgd.sources.base import SourceError
from test_features_v2 import core  # noqa: F401 — a started core, without the real network

NEW = {"version": "9.9.9", "current": "1.0", "newer": True, "page": "https://example.org/r"}
pytestmark = pytest.mark.skipif(selfupdate.os.name == "nt", reason="Windows updates from the release page")


@pytest.fixture
def up(core, tmp_path, monkeypatch):
    """The updates of a packaged copy, with a release that can be found, downloaded and unpacked."""
    app = tmp_path / "apps" / "EZGameDownloader"
    app.mkdir(parents=True)
    u = core.app_updates
    u.app, u.seen, u.found, u.staged, u.swaps = app, [], dict(NEW), [], []
    core.set_emitter(lambda name, payload: u.seen.append((name, payload)))

    async def check(_client, repo):
        u.asked = repo
        return dict(u.found)

    async def download(_client, info, folder, progress):
        folder.mkdir(parents=True, exist_ok=True)
        f = folder / "new.tar.gz"
        f.write_bytes(b"x")
        progress(1, 1)
        return f
    monkeypatch.setattr(selfupdate, "install_dir", lambda: app)
    monkeypatch.setattr(selfupdate, "check", check)
    monkeypatch.setattr(selfupdate, "download", download)
    monkeypatch.setattr(selfupdate, "stage", lambda archive, a, version: u.staged.append((archive.is_file(), a, version)))
    monkeypatch.setattr(selfupdate, "staged_version", lambda a: "9.9.9" if u.staged else None)
    monkeypatch.setattr(selfupdate, "schedule_swap", lambda *a: u.swaps.append(a))
    return u


def states(u):
    return [p["status"] for n, p in u.seen if n == "app_update_progress"]


async def test_from_found_to_restart(up, core):
    st = await up.status()
    assert st["packaged"] and st["can_install"] and not st["staged"] and st["repo"] == selfupdate.DEFAULT_REPO
    assert (await up.check())["version"] == "9.9.9"
    st = await up.status()
    assert st["latest"]["newer"] and st["last_check"] and not st["staged"]
    await up.download()
    assert up.staged == [(True, up.app, "9.9.9")] and states(up) == ["downloading", "unpacking", "ready"]
    assert not list(core.paths.updates.glob("*"))                     # the archive is not kept
    assert (await up.status())["staged"]
    await up.install(["--minimized"])
    assert up.swaps == [(up.app, core.paths.data, core.paths.logs, selfupdate.relaunch_args(["--minimized"]))]
    assert not (await up.status())["staged"]                          # handed over: nothing waits any more


async def test_a_new_version_is_announced_once(up):
    for _ in range(3):
        await up.check()
    assert sum(n == "notify" for n, _p in up.seen) == 1 and sum(n == "app_update" for n, _p in up.seen) == 3
    up.found["version"] = "10.0"
    await up.check()
    assert sum(n == "notify" for n, _p in up.seen) == 2


async def test_a_failed_update_leaves_nothing_to_install(up, core, monkeypatch):
    def broken(*_a):
        raise selfupdate.UpdateError("does not start")
    monkeypatch.setattr(selfupdate, "stage", broken)
    with pytest.raises(SourceError, match="does not start"):
        await up.download()
    assert states(up)[-1] == "failed" and not list(core.paths.updates.glob("*"))
    assert "staged_version" not in json.loads((core.paths.data / "app-update.json").read_text())


async def test_nothing_newer_nothing_downloaded(up):
    up.found["newer"] = False
    with pytest.raises(SourceError, match="newest version"):
        await up.download()
    assert not up.staged and states(up) == []


async def test_a_failed_handover_keeps_the_downloaded_version(up, monkeypatch):
    await up.download()

    def broken(*_a):
        raise selfupdate.UpdateError("no room")
    monkeypatch.setattr(selfupdate, "schedule_swap", broken)
    with pytest.raises(SourceError, match="no room"):
        await up.install([])
    assert (await up.status())["staged"]


async def test_another_repository_is_asked(up, core):
    await up.set_repo("https://github.com/o/r")
    await up.check()
    assert up.asked == "o/r"
    (core.paths.data / "app-update.json").write_text("not json")      # a damaged state file is no obstacle
    assert (await up.status())["repo"] == "o/r"


@pytest.mark.parametrize("on, hours_ago, looks", [(True, 30, True), (True, 2, False), (False, 30, False)])
async def test_a_look_once_a_day(up, core, monkeypatch, on, hours_ago, looks):
    import time
    core.settings.set("check_app_updates", on)
    (core.paths.data / "app-update.json").write_text(json.dumps({"last_check": time.time() - hours_ago * 3600}))
    naps, real = [], asyncio.sleep

    me = asyncio.current_task()

    async def sleep(s):
        if asyncio.current_task() is not me:               # (the app's other background jobs sleep too)
            return await real(s)
        naps.append(s)
        if len(naps) > 1:
            raise asyncio.CancelledError
        await real(0)
    monkeypatch.setattr(selfupdate, "cleanup_previous", lambda _a: False)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await up.run()
    monkeypatch.undo()
    assert (getattr(up, "asked", None) is not None) is looks
