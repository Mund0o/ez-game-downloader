"""What a download is said to be doing, and what the Downloads list knows about its game."""

import asyncio
from types import SimpleNamespace

import pytest

from ezgd.catalog.models import Game
from ezgd.core.download_facts import DownloadFacts
from ezgd.ui.download_text import amount, browser_line, finished_line, left_text, line, main_download, month_line
from standins import stand_in

G = 1024 ** 3


def snap(i, status, done=0, total=4 * G, **more):
    return {"id": i, "title": f"Game {i}", "status": status, "status_detail": "", "downloaded_bytes": done,
            "total_bytes": total, "progress": done / total, "speed": 0, "eta": None, "error": None, **more}


@pytest.mark.parametrize("seconds, text", [
    (None, ""), (float("inf"), ""), (-1, ""), (20, "less than a minute left"), (59 * 60, "59 min left"),
    (3 * 3600 + 120, "3 h 2 min left"), (20 * 3600 + 120, "20 h left"), (3 * 86400, "3 days left")])
def test_time_left(seconds, text):
    assert left_text(seconds) == text


def test_amounts_name_their_unit_once():
    assert amount(11 * G, 18 * G) == "11.0 of 18.0 GB"
    assert amount(100 * 1024 ** 2, 2 * G).startswith("100") and "MB of 2.0 GB" in amount(100 * 1024 ** 2, 2 * G)
    assert "of" not in amount(5 * G, None)


def test_lines():
    assert line(snap(1, "downloading", 2 * G, speed=20 * 1024 ** 2, eta=300)) == \
        "Downloading, 2.0 of 4.0 GB, 20.0 MB/s, 5 min left"
    assert line(snap(1, "paused", 2 * G)) == "Paused, 2.0 of 4.0 GB"
    assert line(snap(1, "queued", status_detail="Waits for the download hours")).endswith("waits for the download hours")
    assert line(snap(1, "failed", error="No room")) == "No room"
    b = {"received": G, "total": 4 * G, "state": "completed", "library": "added", "speed": 0, "eta": None, "error": ""}
    assert browser_line(b) == "Added to your Library"
    assert browser_line({**b, "state": "paused"}) == "Paused, 1.0 of 4.0 GB"
    assert finished_line({"state": "installed"}) == "Unpacked and ready to play" and finished_line({}) == "Downloaded"
    assert month_line(0, 1) == "" and month_line(G, 1).endswith("this month") and "since 27" in month_line(G, 27)


def test_the_box_shows_what_runs_then_what_is_unpacked_then_what_waits():
    snaps = {1: snap(1, "paused"), 2: snap(2, "queued"), 3: snap(3, "downloading", G)}
    assert main_download([1, 2, 3], snaps, [], {})["id"] == 3
    snaps[3]["status"] = "completed"
    x = {3: {"status": "running", "download_id": 3, "archive": "a.rar", "progress": 0.5}}
    now = main_download([1, 2], snaps, [], x)
    assert (now["title"], now["state"], now["progress"]) == ("Game 3", "unpacking", 0.5)
    assert main_download([1, 2], snaps, [], {})["id"] == 2                     # waiting before paused
    b = {"id": 7, "game": "B", "name": "b.zip", "state": "downloading", "received": 1, "total": 2, "speed": 1, "eta": 1}
    assert main_download([1, 2], snaps, [b], {})["browser"] == 7
    assert main_download([], {}, [], {}) is None


def test_facts_of_a_download(tmp_path):
    game = Game("steamrip", "9", "Nine", "https://steamrip.com/9/", cover_url="https://x.test/9.jpg")
    task = SimpleNamespace(game_id=game.id, total_bytes=10 * G, auto_extract=True)
    raw = SimpleNamespace(game_id=None, total_bytes=G, auto_extract=False)
    entry = SimpleNamespace(id=5, download_id=1, game_id=game.id, cover_url=None, status="installed")

    async def entries():
        return [entry]
    core = stand_in(tmp_path, downloads=SimpleNamespace(tasks={1: task, 2: raw}),
                    games=SimpleNamespace(get=lambda i: game if i == game.id else None), library_entries=entries)
    facts = asyncio.run(DownloadFacts(core).of([1, 2, 3]))
    assert facts[1] == {"cover": "https://x.test/9.jpg", "unpack": int(10 * G * 1.15), "entry": 5, "state": "installed"}
    assert facts[2] == {"cover": None, "unpack": None, "entry": None, "state": None}
    assert 3 not in facts                                                       # taken off the list meanwhile


def test_the_browsers_bytes_are_counted_once():
    from ezgd.ui.dialogs.browser import BrowserDownloads
    seen = []
    activity = SimpleNamespace(received=seen.append, wrote=lambda n: None)
    m = SimpleNamespace(actions=SimpleNamespace(core=SimpleNamespace(downloads=SimpleNamespace(activity=activity))))
    d = SimpleNamespace(counted=0)
    for got in (100, 100, 250, 40, 90):                                         # (40: it started over)
        BrowserDownloads._count(m, d, got)
    assert seen == [100, 150, 50]
