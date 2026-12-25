"""Sharing what fixed which crash, as the app does it (ezgd/core/sharing.py): what leaves this computer and when, and
what is taken in. How a report is built and sealed is in test_crowd.py."""

import asyncio
import base64
import json
import time

import pytest

from ezgd.core import crowd_keys
from ezgd.net.client import FetchResult
from ezgd.platform import machine
from test_crowd import FIX, SIG, FakeServer
from test_release_fixes import core  # noqa: F401 — the shared AppCore fixture


class Server(FakeServer):
    """… that counts what it is asked, and can be away or answer nonsense."""

    def __init__(self):
        super().__init__()
        self.asked, self.status, self.away, self.body = [], 200, False, None

    async def fetch(self, url, **kw):
        self.asked.append(url.rsplit("/", 1)[-1])
        await asyncio.sleep(0)
        if self.away:
            raise OSError("no network")
        if self.status != 200 or self.body is not None:
            return FetchResult(url, self.status, {}, self.body or b"")
        return await super().fetch(url, **kw)


@pytest.fixture
def srv(core, tmp_path, monkeypatch):  # noqa: F811
    s = Server()
    monkeypatch.setenv("EZGD_CROWD", "1")
    monkeypatch.setattr(crowd_keys, "SERVER", "https://knowledge.example")
    monkeypatch.setattr(crowd_keys, "ENCRYPT_KEY", s.enc)
    monkeypatch.setattr(crowd_keys, "SIGN_KEY", s.sign)
    monkeypatch.setattr(core.client, "fetch", s.fetch)
    monkeypatch.setattr(core.investigator, "_memory_path", lambda: tmp_path / "mem.json")
    solve(tmp_path, 1)
    return s


def solve(tmp_path, n):
    """This computer has solved ``n`` different failures."""
    me = machine.profile().get("id")
    (tmp_path / "mem.json").write_text(json.dumps({"solved": [
        {"sig": dict(SIG, module=f"m{k}.dll"), "game": "Secret Game", "fixes": [FIX], "machine": {"id": me}}
        for k in range(n)]}))


def sent(core):  # noqa: F811
    f = core.paths.data / "crowd_sent.json"
    return json.loads(f.read_text()) if f.is_file() else []


async def test_switched_off_nothing_goes_out_or_comes_in(core, srv):  # noqa: F811
    assert await core.sharing.refresh() and core.sharing.file().is_file()
    srv.asked.clear()
    core.settings.set("share_knowledge", False)
    core.sharing.publish_soon()
    await asyncio.sleep(0.05)
    assert await core.sharing.submit() == 0 and not await core.sharing.refresh()
    assert srv.asked == [] and srv.received == [] and not core.sharing.enabled()
    assert core.sharing.records() == []                               # nor is what was fetched before still used


@pytest.mark.parametrize("missing", ["SERVER", "ENCRYPT_KEY", "SIGN_KEY"])
async def test_without_the_servers_keys_nothing_is_sent(core, srv, monkeypatch, missing):  # noqa: F811
    monkeypatch.setattr(crowd_keys, missing, "")
    assert not core.sharing.enabled() and await core.sharing.submit() == 0 and srv.asked == []


async def test_a_solved_failure_is_shared_in_the_background_once(core, srv):  # noqa: F811
    core.sharing.publish_soon()
    core.sharing.publish_soon()                                       # two games fixed at once: one report
    for _ in range(100):
        if sent(core):
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.05)
    assert srv.asked == ["report"] and len(sent(core)) == 1


@pytest.mark.parametrize("trouble", ["away", "status"])
async def test_what_did_not_arrive_is_sent_again(core, srv, trouble):  # noqa: F811
    srv.away, srv.status = trouble == "away", 200 if trouble == "away" else 503
    assert await core.sharing.submit() == 0 and sent(core) == []
    srv.away, srv.status = False, 200
    assert await core.sharing.submit() == 1 and len(sent(core)) == 1


async def test_many_go_out_in_batches(core, srv, tmp_path):  # noqa: F811
    solve(tmp_path, 25)
    assert [await core.sharing.submit() for _ in range(3)] == [20, 5, 0]
    assert len(sent(core)) == 25


async def test_an_unsigned_answer_never_replaces_what_is_there(core, srv):  # noqa: F811
    srv.entries = [{"sig": {k: v for k, v in SIG.items() if k not in ("build", "keys")}, "fix": dict(FIX, why=""),
                    "n": 3, "last": time.time(), "vendors": {"amd": 3}}]
    assert await core.sharing.refresh()
    good = core.sharing.file().read_bytes()
    for body, status in ((FakeServer().published(), 200), (b"<html>", 200), (good, 500)):
        srv.body, srv.status = body, status
        assert not await core.sharing.refresh() and core.sharing.file().read_bytes() == good
    srv.away = True
    assert not await core.sharing.refresh()
    assert len(core.sharing.records()) == 1 and [p.name for p in core.paths.data.glob(".crowd*")] == []


async def test_status_for_settings(core, srv):  # noqa: F811
    assert await core.sharing.status() == {"server": True, "on": True, "entries": 0, "updated": None}
    srv.entries = [{"sig": {"code": "c0000005", "module": "a.dll"}, "fix": dict(FIX, why=""), "n": 2, "last": 1,
                    "vendors": {}}]
    await core.sharing.refresh()
    st = await core.sharing.status()
    assert st["entries"] == 1 and time.time() - st["updated"] < 60


async def test_super_deeps_outcomes_only_when_that_is_on(core, srv, monkeypatch):  # noqa: F811
    from ezgd.library import crowd
    key = crowd.scope("hash", "1", {"gpus": [{"vendor": "amd"}]}, "freeze", "candidate")
    row = {"id": "r1", "scope": key, "confirmed_setup": True, "player": True}
    core.fixing._attempts_path().write_text(json.dumps([row]))
    doc = json.dumps({"v": 1, "generated": time.time(), "entries": [],
                      "rates": [{"scope": key, "passed": 4, "total": 5}]})
    monkeypatch.setattr(srv, "published", lambda: json.dumps(
        {"doc": doc, "sig": base64.b64encode(srv.signer.sign(doc.encode())).decode()}).encode())
    await core.sharing.refresh()
    core.settings.set("share_super_deep_outcomes", False)
    assert core.sharing.rates() == {}
    await core.sharing.submit()
    assert not any("scope" in r for r in srv.open(srv.received[-1])["records"])
    core.settings.set("share_super_deep_outcomes", True)
    assert core.sharing.rates() == {key: (4, 5)}
    assert await core.sharing.submit() == 1
    assert srv.open(srv.received[-1])["records"] == [{"scope": key, "passed": True}]
    core.settings.set("share_knowledge", False)
    assert core.sharing.rates() == {}


async def test_taken_in_first_then_sent_every_twelve_hours(core, srv, monkeypatch):  # noqa: F811
    naps, real = [], asyncio.sleep

    me = asyncio.current_task()

    async def sleep(s):
        if asyncio.current_task() is not me:               # (the app's other background jobs sleep too)
            return await real(s)
        if s:
            naps.append(s)
        if len(naps) > 2:
            raise asyncio.CancelledError
        await real(0)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await core.sharing.run()
    monkeypatch.undo()
    assert srv.asked == ["knowledge", "report", "knowledge"] and naps == [60, 12 * 3600, 12 * 3600]


async def test_the_old_shared_folders_files_are_removed_links_are_not_followed(core, tmp_path):  # noqa: F811
    me, d = machine.profile().get("id") or "this", tmp_path / "sync" / "EZ Game knowledge"
    d.mkdir(parents=True)
    (core.paths.config / "knowledge-code").write_text("x")
    (d / f"{me}.ezk").write_text("mine")
    (d / "other.ezk").write_text("someone else's")
    target = tmp_path / "precious"
    target.write_text("keep")
    (d / f"{me}.json").symlink_to(target)
    core.settings.set("save_sync_dir", str(tmp_path / "sync"))
    core.sharing.forget_old_way()
    assert not (d / f"{me}.ezk").exists() and not (core.paths.config / "knowledge-code").exists()
    assert (d / "other.ezk").exists() and target.read_text() == "keep" and (d / f"{me}.json").is_symlink()
