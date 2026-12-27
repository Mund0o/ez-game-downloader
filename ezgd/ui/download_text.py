"""What a download is doing, in words — the same words on the Downloads page and in the sidebar's box."""

from __future__ import annotations

import time

from ezgd.core.fsutil import format_bytes, format_speed

ACTIVE = {"metadata", "checking", "downloading", "verifying"}
FINISHED = {"completed", "failed", "cancelled"}
CLEARED = {"completed", "cancelled"}               # what "Clear finished" takes away (a failed one can be tried again)
LIVE_BROWSER = {"downloading", "queued", "paused"}


def left_text(seconds: float | None) -> str:
    """"4 min left" — rough on purpose: a countdown in seconds jumps about and says no more."""
    if seconds is None or seconds < 0 or seconds == float("inf"):
        return ""
    if seconds < 60:
        return "less than a minute left"
    m = round(seconds / 60)
    if m < 60:
        return f"{m} min left"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h} h {m} min left" if m and h < 10 else f"{h} h left"
    return f"{h // 24} days left"


def amount(done: int | None, total: int | None) -> str:
    """"11.3 of 18.0 GB" (the unit once when both have the same)."""
    if not total:
        return format_bytes(done or 0)
    a, b = format_bytes(done or 0), format_bytes(total)
    return f"{a.split()[0]} of {b}" if a.split()[-1] == b.split()[-1] else f"{a} of {b}"


def line(snap: dict, unpacking: dict | None = None) -> str:
    """One download's line: what it does, how far it is, how fast, how long still."""
    s, detail = snap["status"], snap.get("status_detail") or ""
    size = amount(snap["downloaded_bytes"], snap["total_bytes"])
    if s == "completed":
        return unpack_line(unpacking) or "Downloaded"
    if s == "failed":
        return snap.get("error") or "It did not work"
    if s == "cancelled":
        return "Cancelled"
    if s == "paused":
        return f"Paused, {size}"
    if s == "queued":
        return f"{size}, {detail[0].lower() + detail[1:]}" if detail else f"{size}, waiting its turn"
    if s in ("checking", "verifying"):
        return ", ".join(x for x in ("Checking files", detail) if x)
    if s == "metadata":
        return detail or "Asking for the file list"
    if detail:                                      # connecting, retrying, looking for peers …
        return f"{detail}, {size}"
    return ", ".join(x for x in ("Downloading", size, format_speed(snap["speed"]) if snap["speed"] else "",
                                 left_text(snap["eta"])) if x)


def unpack_line(x: dict | None) -> str:
    if not x:
        return ""
    if x["status"] == "running":
        return "Adding it to your Library" if x.get("phase") == "adding" else f"Unpacking, {x['progress'] * 100:.0f}%"
    if x["status"] == "failed":
        return f"Unpacking did not work: {x.get('error', '')}"
    return ""


def browser_line(s: dict) -> str:
    size = amount(s["received"], s["total"])
    if s["state"] in LIVE_BROWSER:
        if s.get("note"):
            return f"{size}, {s['note']}"
        if s["state"] == "paused":
            return f"Paused, {size}"
        if s["state"] == "queued":
            return f"{size}, waiting its turn"
        return ", ".join(x for x in ("Downloading", size, format_speed(s["speed"]) if s["speed"] else "",
                                     left_text(s["eta"])) if x)
    if s["state"] == "completed":
        lib = s["library"]
        return {"adding": "Adding it to your Library", "added": "Added to your Library", "": "Downloaded"}.get(lib, lib)
    return "Cancelled" if s["state"] == "cancelled" else f"It did not work: {s['error']}"


def main_download(order: list[int], snaps: dict[int, dict], browser: list[dict], unpacking: dict[int, dict]) -> dict | None:
    """The one download the sidebar's box shows: what runs first, else what is being unpacked, else what waits.
    ``{"id"/"browser", "title", "progress", "line", "state"}`` — state: running, unpacking, waiting or paused."""
    def of(s: dict, state: str) -> dict:
        return {"id": s["id"], "title": s["title"], "progress": s["progress"], "line": line(s), "state": state,
                "speed": s["speed"], "eta": s["eta"]}

    def of_browser(b: dict, state: str) -> dict:
        return {"browser": b["id"], "title": b["game"] or b["name"], "line": browser_line(b), "state": state,
                "progress": b["received"] / b["total"] if b["total"] else 0.0, "speed": b["speed"], "eta": b["eta"]}
    known = [snaps[i] for i in order if i in snaps]
    known += [s for i, s in snaps.items() if i not in order and s["status"] not in FINISHED]     # (just added)
    for s in known:
        if s["status"] in ACTIVE:
            return of(s, "running")
    for b in browser:
        if b["state"] == "downloading":
            return of_browser(b, "running")
    for x in unpacking.values():
        if x["status"] == "running":
            did = x.get("download_id")
            return {"id": did, "title": (snaps.get(did) or {}).get("title") or x["archive"], "progress": x["progress"],
                    "line": unpack_line(x), "state": "unpacking", "speed": 0, "eta": None}
    for state, want in (("waiting", "queued"), ("paused", "paused")):
        for s in known:
            if s["status"] == want:
                return of(s, state)
        for b in browser:
            if b["state"] == want:
                return of_browser(b, state)
    return None


def short_speed(n: float) -> str:
    """"32 MB/s": as short as it can be and still say something."""
    if n >= 10 * 1024 ** 2:
        return f"{n / 1024 ** 2:.0f} MB/s"
    if n >= 0.05 * 1024 ** 2:
        return f"{n / 1024 ** 2:.1f} MB/s"
    return f"{n / 1024:.0f} KB/s" if n >= 1024 else "0 MB/s"


def finished_line(facts: dict) -> str:
    """What became of a finished download (``facts``: see core.download_facts)."""
    return {"installed": "Unpacked and ready to play", "extracted": "Unpacked, needs a little setup in the Library",
            "extracting": "Unpacking", "broken": "Its files are not there any more",
            "downloaded": "Downloaded, not unpacked yet"}.get(facts.get("state") or "", "Downloaded")


def month_line(total: int, since: int) -> str:
    """How much was downloaded this month — from the day counting began (``since``), when that was not the first."""
    if not total:
        return ""
    return f"{format_bytes(total)} downloaded " + ("this month" if since <= 1 else f"since {since} {time.strftime('%b')}")
