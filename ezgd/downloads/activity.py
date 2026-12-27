"""What the downloads are really doing right now: bytes from the internet, bytes written to and read from the disk.

Only bytes the app itself moved are counted, where they are moved: the HTTP engine's chunks, libtorrent's own
counters, the in-app browser's downloads, and what the unpacker reads and writes. Nothing here is estimated, and a game
that is being played is not in these numbers. (/proc/self/io was tried: it also counts every ended child process.)

Counting may happen in any thread; ``tick`` is called about once a second by the download queue."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

HISTORY = 120                     # seconds the graph shows
SMOOTH = 3                        # ticks the shown speeds are averaged over
MB = 1024 * 1024


class Activity:
    SAVE_EVERY = 60.0

    def __init__(self, file: Path | None = None, clock=time.monotonic, today=time.localtime):
        self.file = file
        self._clock, self._today = clock, today
        self._lock = threading.Lock()
        self._net = self._written = self._read = 0       # since the last tick
        self._waited = 0.0                               # s spent waiting for the disk since the last tick
        self._last = clock()
        self.history: deque[tuple[float, float, float]] = deque(maxlen=HISTORY)       # bytes/s: net, write, read
        self._disk_waits: deque[float] = deque(maxlen=10)       # share of each tick spent waiting for the disk
        self.fastest = 0.0                               # the best (smoothed) download speed since the app was opened
        self._seconds = self._moved = 0.0                # time with bytes coming in, and those bytes (the average)
        self.month, self.month_bytes, self.month_since = self._this_month(), 0, self._day()
        self._saved = clock()
        self._load()

    # ------------------------------------------------------------ counting (any thread)
    def received(self, n: int) -> None:
        with self._lock:
            self._net += n

    def wrote(self, n: int, waited: float = 0.0) -> None:
        with self._lock:
            self._written += n
            self._waited += waited

    def read(self, n: int) -> None:
        with self._lock:
            self._read += n

    def disk_waited(self, seconds: float) -> None:
        with self._lock:
            self._waited += seconds

    # ------------------------------------------------------------ once a second
    def tick(self) -> float:
        """Turns what was counted into speeds. Returns the seconds since the last one (0: too soon, nothing done)."""
        now = self._clock()
        dt = now - self._last
        if dt < 0.9:
            return 0.0
        self._last = now
        with self._lock:
            net, written, read, waited = self._net, self._written, self._read, self._waited
            self._net = self._written = self._read = 0
            self._waited = 0.0
        self.history.append((net / dt, written / dt, read / dt))
        self._disk_waits.append(min(1.0, waited / dt))
        if net:
            self._seconds += dt
            self._moved += net
        if len(self.history) >= SMOOTH:                  # (one lucky second is not a speed)
            self.fastest = max(self.fastest, self.speeds()[0])
        self._count_month(net)
        if now - self._saved > self.SAVE_EVERY:
            self.save()
        return dt

    def speeds(self) -> tuple[float, float, float]:
        """Internet, disk write and disk read in bytes/s, over the last few seconds."""
        last = list(self.history)[-SMOOTH:]
        if not last:
            return 0.0, 0.0, 0.0
        return tuple(sum(x[k] for x in last) / len(last) for k in range(3))

    @property
    def average(self) -> float:
        return self._moved / self._seconds if self._seconds else 0.0

    @property
    def disk_wait(self) -> float:
        """How much of the last seconds went into waiting for the disk (0…1)."""
        return sum(self._disk_waits) / len(self._disk_waits) if self._disk_waits else 0.0

    # ------------------------------------------------------------ this month
    def _this_month(self) -> str:
        return time.strftime("%Y-%m", self._today())

    def _day(self) -> int:
        return self._today().tm_mday

    def _count_month(self, net: int) -> None:
        month = self._this_month()
        if month != self.month:
            self.month, self.month_bytes, self.month_since = month, 0, 1
        self.month_bytes += net

    def _load(self) -> None:
        if self.file is None:
            return
        try:
            d = json.loads(self.file.read_text("utf-8"))
            if d["month"] == self.month:
                self.month_bytes, self.month_since = int(d["bytes"]), int(d["since"])
            else:
                self.month_since = 1                     # (counted before: this month is counted from its first day)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("this month's download total could not be read: %s", exc)

    def save(self) -> None:
        self._saved = self._clock()
        if self.file is None:
            return
        try:
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"month": self.month, "bytes": self.month_bytes, "since": self.month_since}),
                           "utf-8")
            os.replace(tmp, self.file)
        except OSError as exc:
            log.warning("this month's download total could not be saved: %s", exc)

    def snapshot(self) -> dict:
        net, write, read = self.speeds()
        return {"net": net, "write": write, "read": read, "fastest": self.fastest, "average": self.average,
                "history": list(self.history), "month_bytes": self.month_bytes, "month_since": self.month_since}


@dataclass
class Situation:
    """What the queue knows when someone asks why it is not faster."""
    net: float = 0.0
    fastest: float = 0.0
    disk_wait: float = 0.0
    active: int = 0
    from_sites: int = 0                   # of those, direct downloads (not torrents) that have been running a while
    limit: int = 0                        # bytes/s in force, 0: none
    for_game: bool = False                # … because a game is being played
    waits_until: str | None = None
    unpacking: int = 0


def reason(s: Situation) -> dict | None:
    """Why the downloads are not (or not faster) on their way, as ``{"kind", "text"}`` — None when there is nothing to
    explain. It says only what was measured: whose fault a slow connection is cannot be seen from here."""
    if s.waits_until:
        return {"kind": "hours", "text": f"Waiting until {s.waits_until}, when your download hours start."}
    if not s.active:
        return {"kind": "unpacking", "text": "Nothing is downloading. The disk is busy unpacking."} \
            if s.unpacking else None
    if s.limit and s.net >= 0.8 * s.limit:
        speed = _speed(s.limit)
        return {"kind": "game", "text": f"Slowed to {speed} while you play. Full speed comes back when you quit."} \
            if s.for_game else {"kind": "limit", "text": f"Your speed limit of {speed} is what holds it back."}
    if s.disk_wait >= 0.5:
        return {"kind": "disk", "text": "Your disk can't keep up: the download waits for it to finish writing."}
    if s.from_sites and s.fastest >= 2 * MB and s.net < 0.25 * s.fastest:
        return {"kind": "slow", "text": f"Slower than usual ({_speed(s.fastest)} at best since you opened the app). Your disk is keeping "
                                        "up, so it's the site or the connection."}
    return None


def _speed(n: float) -> str:
    return f"{n / MB:.0f} MB/s" if n >= 10 * MB else f"{n / MB:.1f} MB/s" if n >= MB else f"{n / 1024:.0f} KB/s"
