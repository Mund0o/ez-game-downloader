"""Steam friends for the quick menu and couch mode's Friends tab, and our overlay's line to the Steam client.

``steamfriends`` reads friends lists and makes Steam's links, ``steambridge`` talks to the running Steam client; this
decides which of them answers, keeps the list for a moment, holds back spammed invites and turns what goes wrong
into messages for the player."""

from __future__ import annotations

import asyncio
import logging
import time

from ezgd.core.settings import SettingsStore
from ezgd.library.manager import LibraryManager
from ezgd.net.client import SafeHttpClient
from ezgd.platform import steam, steambridge, steamfriends
from ezgd.sources.base import SourceError

log = logging.getLogger(__name__)


class SteamFriends:
    TTL = 25.0                               # seconds a fetched friends list is reused (both views ask often)

    def __init__(self, settings: SettingsStore, library: LibraryManager, client: SafeHttpClient):
        self.settings = settings
        self.library = library               # where Steam is, starting it, and whether a game runs
        self.client = client
        self.bridge = steambridge.Bridge()   # (connects when first asked)
        self._cache: tuple[tuple, dict] | None = None        # ((key, through the client?), the list)
        self._invite_limit = steambridge.InviteLimiter()

    async def load(self, force: bool = False) -> dict:
        """Steam friends with their live status (see platform.steamfriends)."""
        key = self.settings.settings.steam_web_api_key
        bridged = bool(self.settings.settings.own_overlay)
        cached = self._cache
        if cached is not None and not force and cached[0] == (key, bridged) and \
                time.time() - cached[1]["at"] < self.TTL:
            return cached[1]
        if bridged:                     # our overlay: the Steam client's own list — live, without a Web API key
            try:
                raw = await self.bridge.friends()
                me = steamfriends.my_steamid(self.library.steam_root()) or ""
                data = steamfriends.from_client_list(raw, me)
                self._cache = ((key, bridged), data)
                return data
            except steambridge.BridgeError as exc:
                log.info("Steam friends: the Steam client did not answer (%s) — the Web API instead", exc)
        try:
            data = await steamfriends.load(self.client, self.library.steam_root(), key)
        except steamfriends.FriendsError as exc:
            raise RuntimeError(str(exc)) from None
        self._cache = ((key, bridged), data)
        return data

    # ------------------------------------------------------------ our overlay: the Steam client bridge
    async def bridge_status(self) -> dict:
        """Is the Steam client bridge set up (debugging switched on) and answering?"""
        root = self.library.steam_root()
        running = await asyncio.to_thread(steam.is_steam_running)
        ready = await self.bridge.ready() if running else False
        return {"set_up": steambridge.switched_on(root), "steam_running": running, "ready": ready}

    async def bridge_setup(self) -> dict:
        """The player agreed (Settings → Our overlay): switch Steam's debugging interface on and restart Steam once
        so it takes effect — never while a game is running."""
        root = self.library.steam_root()
        if root is None:
            raise SourceError("Steam was not found on this computer.")
        running = await asyncio.to_thread(steam.is_steam_running)
        if running and await self.bridge.ready():
            steambridge.switch_on(root)                  # (already answering: nothing to restart)
            return await self.bridge_status()
        if running and self.library.running_ids():
            raise SourceError("Close your game first — Steam has to restart once.")
        steambridge.switch_on(root)
        if running:
            log.info("our overlay: restarting Steam once to switch its debugging interface on")
            if not await asyncio.to_thread(steam.shutdown_steam):
                raise SourceError("Steam did not close. Close it yourself (Steam → Exit) and start it again.")
        await asyncio.to_thread(self.library.start_steam)
        for _ in range(60):                              # (Steam's friends page is up a little after Steam)
            if await self.bridge.ready():
                break
            await asyncio.sleep(1)
        return await self.bridge_status()

    async def chats(self) -> dict:
        """Your game and every Steam chat (unread, last message, an invite you got) — for our overlay."""
        try:
            return await self.bridge.state()
        except steambridge.BridgeError as exc:
            raise RuntimeError(str(exc)) from None

    async def history(self, accountid: int, limit: int = 40) -> list[dict]:
        try:
            return await self.bridge.history(accountid, limit)
        except steambridge.BridgeError as exc:
            raise RuntimeError(str(exc)) from None

    async def send(self, accountid: int, text: str) -> None:
        try:
            await self.bridge.send(accountid, text)
        except steambridge.BridgeError as exc:
            raise RuntimeError(str(exc)) from None
        log.info("our overlay: message sent")

    async def invite(self, accountid: int) -> str:
        """One click: Steam's own "Invite to Game" for the game you are in (lobby or connect string). Invites that
        keep coming to the same friend wait out a growing cool-down (steambridge.InviteLimiter)."""
        no = self._invite_limit.refusal(int(accountid), time.monotonic())
        if no:
            raise RuntimeError(no)
        try:
            how = await self.bridge.invite(accountid)
        except steambridge.BridgeError as exc:
            raise RuntimeError(str(exc)) from None
        self._invite_limit.sent(int(accountid), time.monotonic())
        log.info("our overlay: invite sent (%s)", how)
        return how

    async def open_url(self, url: str) -> None:
        """A steam:// link (join a lobby, accept an invite) handed to Steam inside the client — no window."""
        if not steambridge.allowed_url(url):
            raise ValueError("Only Steam's join, chat and profile links are opened.")
        try:
            await self.bridge.open_url(url)
        except steambridge.BridgeError:
            await asyncio.to_thread(steam.open_steam_url, url)

    async def open_friend(self, action: str, friend: dict) -> str:
        """chat | invite | join | launch | profile: hand the friend's Steam link to Steam (invite: their chat — Steam
        has no link that sends an invite; its friends list does, from the menu by their name)."""
        url = {"chat": lambda f: steamfriends.chat_url(f["steamid"]),
               "invite": lambda f: steamfriends.chat_url(f["steamid"]),
               "profile": lambda f: steamfriends.profile_url(f["steamid"]),
               "join": steamfriends.join_url, "launch": steamfriends.launch_url}[action](friend)
        if not url:
            raise RuntimeError("Nothing to join right now." if action == "join" else "Steam has no game to start.")
        await asyncio.to_thread(steam.open_steam_url, url)
        log.info("Steam friends: %s %s", action, friend.get("name", ""))
        return url
