"""Steam friends and the Steam client bridge as the window uses them (ezgd/core/friends.py): what is asked again and
what is reused, how our overlay is set up, and that Steam's troubles arrive as plain messages."""

import asyncio

import pytest

from ezgd.platform import steam as steam_mod, steambridge as sb, steamfriends as sf
from ezgd.sources.base import SourceError
from test_steam_friends import core  # noqa: F401 — a started core

BUDDY = 101


class Client:
    """The Steam client's side of the bridge."""

    def __init__(self, ready=True, down=False):
        self.is_ready, self.down, self.did = ready, down, []

    async def ready(self):
        return self.is_ready

    def __getattr__(self, name):
        async def call(*a):
            if self.down:
                raise sb.BridgeError("Steam is not running.")
            self.did.append((name, *a))
            return {"state": {"chats": []}, "history": ["hi"], "invite": "lobby"}.get(name)
        return call


@pytest.fixture
def friends(core, monkeypatch, tmp_path):  # noqa: F811
    f = core.friends
    f.bridge = Client()
    f.steam = tmp_path / "Steam"
    f.steam.mkdir()
    f.steps, f.running, f.playing = [], True, []
    monkeypatch.setattr(core.library, "steam_root", lambda: f.steam)
    monkeypatch.setattr(core.library, "running_ids", lambda: f.playing)

    def start():
        f.steps.append("start")
        f.bridge.is_ready = True

    def stop():
        f.steps.append("stop")
        return True
    monkeypatch.setattr(core.library, "start_steam", start)
    monkeypatch.setattr(steam_mod, "shutdown_steam", stop)
    monkeypatch.setattr(steam_mod, "is_steam_running", lambda: f.running)
    monkeypatch.setattr(steam_mod, "open_steam_url", lambda url: f.steps.append(url))
    return f


async def test_the_list_is_reused_for_a_moment(friends, core, monkeypatch):  # noqa: F811
    import time
    asked = []

    async def web(_client, _root, key):
        asked.append(key)
        return {"at": time.time(), "friends": [], "error": ""}
    monkeypatch.setattr(sf, "load", web)
    await friends.load()
    assert await friends.load() is await friends.load() and len(asked) == 1
    await friends.load(force=True)
    assert len(asked) == 2
    core.settings.set("steam_web_api_key", "ABC")                     # another key: another list
    await friends.load()
    assert asked[-1] == "ABC" and len(asked) == 3
    monkeypatch.setattr(friends, "TTL", 0)
    await friends.load()
    assert len(asked) == 4


async def test_steams_troubles_are_plain_messages(friends, monkeypatch):
    async def web(*_a):
        raise sf.FriendsError("Steam did not accept the key.")
    monkeypatch.setattr(sf, "load", web)
    with pytest.raises(RuntimeError, match="did not accept"):
        await friends.load()
    friends.bridge = Client(down=True)
    for ask in (friends.chats(), friends.history(BUDDY), friends.send(BUDDY, "hi"), friends.invite(BUDDY)):
        with pytest.raises(RuntimeError, match="not running"):
            await ask


async def test_chats_go_to_the_client(friends):
    assert await friends.chats() == {"chats": []} and await friends.history(BUDDY, 20) == ["hi"]
    await friends.send(BUDDY, "hello")
    assert friends.bridge.did == [("state",), ("history", BUDDY, 20), ("send", BUDDY, "hello")]


async def test_an_invite_that_failed_does_not_count(friends):
    up, friends.bridge = friends.bridge, Client(down=True)
    with pytest.raises(RuntimeError, match="not running"):
        await friends.invite(BUDDY)
    friends.bridge = up
    assert await friends.invite(BUDDY) == "lobby"                     # no cool-down from the failed one
    with pytest.raises(RuntimeError, match="already sent"):
        await friends.invite(BUDDY)
    assert await friends.invite(BUDDY + 1) == "lobby"                 # … and none for somebody else
    assert len(up.did) == 2


async def test_only_steams_own_links_are_opened(friends):
    for bad in ("https://example.org", "steam://run/480//-exec evil", "file:///etc/passwd"):
        with pytest.raises(ValueError):
            await friends.open_url(bad)
    assert friends.bridge.did == [] and friends.steps == []
    link = "steam://joinlobby/730/109775241/76561197960265829"
    await friends.open_url(link)
    assert friends.bridge.did == [("open_url", link)] and friends.steps == []
    friends.bridge = Client(down=True)                                # the client does not answer: the system's way
    await friends.open_url(link)
    assert friends.steps == [link]


async def test_setting_our_overlay_up_restarts_steam_once(friends):
    friends.bridge.is_ready = False
    assert await friends.bridge_status() == {"set_up": False, "steam_running": True, "ready": False}
    assert await friends.bridge_setup() == {"set_up": True, "steam_running": True, "ready": True}
    assert friends.steps == ["stop", "start"]
    assert (await friends.bridge_setup())["ready"] and friends.steps == ["stop", "start"]     # answering: left alone


async def test_setting_up_never_closes_steam_under_a_game(friends):
    friends.bridge.is_ready, friends.playing = False, [7]
    with pytest.raises(SourceError, match="Close your game first"):
        await friends.bridge_setup()
    assert friends.steps == [] and not sb.switched_on(friends.steam)


async def test_setting_up_when_steam_is_closed_or_will_not_close(friends, monkeypatch):
    friends.running = friends.bridge.is_ready = False
    await friends.bridge_setup()
    assert friends.steps == ["start"]                                 # nothing to close first
    friends.running, friends.bridge.is_ready = True, False
    monkeypatch.setattr(steam_mod, "shutdown_steam", lambda: False)
    with pytest.raises(SourceError, match="did not close"):
        await friends.bridge_setup()
    friends.steam = None
    with pytest.raises(SourceError, match="not found"):
        await friends.bridge_setup()


async def test_setting_up_gives_up_waiting_after_a_minute(friends, monkeypatch, core):  # noqa: F811
    friends.bridge.is_ready, naps, real = False, [], asyncio.sleep
    monkeypatch.setattr(core.library, "start_steam", lambda: None)    # it starts, but never answers

    me = asyncio.current_task()

    async def sleep(s):
        if asyncio.current_task() is not me:               # (the app's other background jobs sleep too)
            return await real(s)
        naps.append(s)
        await real(0)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    st = await friends.bridge_setup()
    assert not st["ready"] and naps.count(1) == 60
