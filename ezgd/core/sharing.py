"""What fixed which crash, shared with everyone and learned from everyone.

``crowd`` makes and checks the records (anonymous, sealed for the server, signed by it); this decides when they
travel: a solved failure goes out in the background, everyone's knowledge comes in twice a day — and nothing moves
in either direction while sharing is switched off."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Callable, Coroutine

from ezgd.core import crowd_keys
from ezgd.core.settings import SettingsStore
from ezgd.library import crowd, repair_reports, script_repair, tracer
from ezgd.net.client import SafeHttpClient
from ezgd.platform import machine
from ezgd.platform.paths import AppPaths

log = logging.getLogger(__name__)


class SharedFixes:
    EVERY = 12 * 3600                        # the published knowledge is fetched (and unsent reports sent) this often

    def __init__(self, paths: AppPaths, settings: SettingsStore, client: SafeHttpClient, *,
                 memory: Callable[[], Path], attempts: Callable[[], Path], soon: Callable[[Coroutine], None]):
        """``memory``: the file of failures solved here; ``attempts``: the file of repairs and what the player said
        about them; ``soon``: runs something in the background."""
        self.paths = paths
        self.settings = settings
        self.client = client
        self._memory = memory
        self._attempts = attempts
        self._soon = soon
        self._sending = asyncio.Lock()       # one report at a time: nothing is sent twice
        self._cache: tuple[float, list[dict]] | None = None          # (the file's time, its records)

    def enabled(self) -> bool:
        return bool(self.settings.settings.share_knowledge and crowd_keys.SERVER and crowd_keys.ENCRYPT_KEY
                    and crowd_keys.SIGN_KEY and os.environ.get("EZGD_CROWD", "1") != "0")   # (tests: never the real one)

    def file(self) -> Path:
        return self.paths.data / "crowd_knowledge.json"

    def records(self) -> list[dict]:
        """What everyone solved: the server's signed knowledge (its signature checked again whenever it is read)."""
        if not self.settings.settings.share_knowledge:
            return []
        f = self.file()
        try:
            stamp = f.stat().st_mtime
        except OSError:
            return []
        if self._cache and self._cache[0] == stamp:
            return self._cache[1]
        doc = crowd.verify(f.read_bytes(), crowd_keys.SIGN_KEY)
        recs = crowd.records_from(doc) if doc else []
        self._cache = (stamp, recs)
        return recs

    def rates(self) -> dict:
        """How often the setups Super Deep can try worked for others: {scope: (passed, total)}. Only for players who
        share their own outcomes."""
        if not (self.enabled() and self.settings.settings.share_super_deep_outcomes):
            return {}
        return crowd.signed_rates(self.file(), crowd_keys.SIGN_KEY)

    def publish_soon(self) -> None:
        """A failure was solved: share it (anonymous, sealed for the server — crowd.py), in the background."""
        if self.enabled():
            self._soon(self.submit())

    async def submit(self) -> int:
        """Send what this computer solved and has not sent yet; returns how many records the server kept."""
        if not self.enabled():
            return 0
        async with self._sending:
            sent_file = self.paths.data / "crowd_sent.json"
            sent = crowd.load_sent(sent_file)
            solved = tracer._load_memory(self._memory())["solved"]
            rows = repair_reports.load(self._attempts())
            eligible = crowd.confirmed(solved, rows)
            records, ids = crowd.reports(eligible, machine.profile(), sent)
            if script_repair.SUPER_DEEP_READY and self.settings.settings.share_super_deep_outcomes:
                votes, vote_ids = crowd.votes(rows, sent)
                records.extend(votes)
                ids.extend(vote_ids)
            if not records:
                return 0
            body = json.dumps(crowd.seal({"v": 1, "records": records[:20]}, crowd_keys.ENCRYPT_KEY)).encode()
            try:
                res = await self.client.fetch(crowd_keys.SERVER.rstrip("/") + "/v1/report", method="POST",
                                              content=body, headers={"Content-Type": "application/json"},
                                              max_bytes=64 * 1024, polite=False)
            except Exception as exc:
                log.info("sharing what was solved failed: %s", exc)
                return 0
            if res.status != 200:
                log.info("the knowledge server answered HTTP %s", res.status)
                return 0
            try:
                kept = int(json.loads(res.content).get("kept") or 0)
            except (ValueError, AttributeError, TypeError):
                kept = 0
            # Older servers ignore scope votes. Retry unacknowledged batches after upgrade.
            if not any("scope" in r for r in records[:20]) or kept == len(ids[:20]):
                crowd.save_sent(sent_file, sent | set(ids[:20]))
            log.info("shared %d solved failure(s) (anonymous, sealed for the server)", kept)
            return kept

    async def refresh(self) -> bool:
        """Fetch everyone's knowledge; kept only when the server's signature is valid."""
        if not self.enabled():
            return False
        try:
            res = await self.client.fetch(crowd_keys.SERVER.rstrip("/") + "/v1/knowledge",
                                          max_bytes=crowd.MAX_KNOWLEDGE, polite=False)
        except Exception as exc:
            log.info("fetching everyone's knowledge failed: %s", exc)
            return False
        if res.status != 200 or crowd.verify(res.content, crowd_keys.SIGN_KEY) is None:
            log.warning("the knowledge download was refused (HTTP %s, or not signed by the server)", res.status)
            return False
        f = self.file()
        tmp = f.with_name(f".{f.name}.tmp")
        tmp.write_bytes(res.content)
        os.replace(tmp, f)
        return True

    async def run(self) -> None:
        await asyncio.sleep(60)                         # (out of the way of the start)
        while True:
            try:
                if await self.refresh():
                    await self.submit()
            except Exception:
                log.exception("everyone's knowledge: update failed")
            await asyncio.sleep(self.EVERY)

    async def status(self) -> dict:
        """For Settings: whether sharing works, and how much everyone's knowledge holds."""
        recs = await asyncio.to_thread(self.records)
        try:
            updated = self.file().stat().st_mtime
        except OSError:
            updated = None
        return {"server": bool(crowd_keys.SERVER), "on": self.enabled(), "entries": len(recs), "updated": updated}

    def forget_old_way(self) -> None:
        """Before 0.5.8 the knowledge went to the synced folder (with a sharing code): this computer's file and its
        code are removed."""
        try:
            (self.paths.config / "knowledge-code").unlink(missing_ok=True)
            sync = self.settings.settings.save_sync_dir
            if sync:
                d = Path(sync) / "EZ Game knowledge"
                me = machine.profile().get("id") or "this"
                for name in (f"{me}.ezk", f"{me}.json"):
                    p = d / name
                    if p.is_file() and not p.is_symlink():
                        p.unlink()
        except OSError:
            pass
