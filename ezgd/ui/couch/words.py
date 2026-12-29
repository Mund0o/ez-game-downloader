"""What couch mode calls things: its tabs, times. (No drawing, no window.)"""

from __future__ import annotations

import time

TABS = ["Home", "Library", "Store", "Wishlist", "Friends", "Downloads", "Settings"]
T_HOME, T_LIBRARY, T_STORE, T_WISHLIST, T_FRIENDS, T_DOWNLOADS, T_SETTINGS = range(len(TABS))
X_INDEX = len(TABS)                       # the ✕ is the last item of the top bar
ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9", "x": "10"}


def _numerals(key: str) -> str:
    """"hades ii" and "hades 2" are the same game."""
    return " ".join(ROMAN.get(w, w) for w in key.split())


def clock_text(t: float | None = None) -> str:
    """The time the way most people read it: 3:07 PM (not 15:07)."""
    lt = time.localtime(t)
    return f"{(lt.tm_hour % 12) or 12}:{lt.tm_min:02d} {'AM' if lt.tm_hour < 12 else 'PM'}"


def playtime(seconds: int) -> str:
    if seconds < 60:
        return "Not played yet" if not seconds else "Played less than a minute"
    h, m = divmod(seconds // 60, 60)
    return f"{h} h {m} min played" if h else f"{m} min played"
