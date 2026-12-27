"""One Download button for a page's many links: which one it takes, and where the others are."""

import pytest
from PySide6.QtWidgets import QPushButton

from ezgd.catalog.models import DownloadMethod, Game, GameGroup, MethodKind
from ezgd.downloads.ways import ways
from ezgd.ui.widgets.game_facts import room, short_text, summary
from test_ui import ui                                           # noqa: F401

GB = 1024 ** 3


def link(label, kind=MethodKind.DIRECT, ok=True, size=None):
    name = label.split(" — ")[1] if " — " in label else None
    return DownloadMethod(kind, label, f"https://h.example/{label}", supported=ok, file_name=name, size_bytes=size)


TORRENT = link("Torrent (magnet)", MethodKind.TORRENT)
PARTS = [link(f"Pixeldrain — G.part{n}.rar", size=GB) for n in (2, 1, 3)]
SITE = [link(f"DataNodes — G.part{n:03}.rar", MethodKind.EXTERNAL, False) for n in range(1, 438)]


def test_links_are_put_together_and_the_best_comes_first():
    fix = link("Pixeldrain — G_Fix_Repair.rar (fix files only)")
    gofile = link("Gofile", MethodKind.EXTERNAL, False)
    found = ways([gofile, fix, *SITE, TORRENT, *PARTS])
    assert [(w.kind, w.name, len(w.indices)) for w in found] == [
        ("parts", "Pixeldrain", 3), ("torrent", "Torrent", 1), ("browser", "Gofile", 1), ("browser_parts", "DataNodes", 437),
        ("direct", "Pixeldrain", 1)]
    assert found[0].size == 3 * GB and found[0].indices == (441, 440, 442)            # in the parts' order
    assert found[-1].extra and not found[0].extra
    assert ways([fix])[0].extra and ways(None) == []                                  # a page with only a fix


def test_a_set_that_is_not_all_in_the_app_is_not_one_click():
    [w] = ways([PARTS[0], link("Pixeldrain — G.part1.rar", MethodKind.EXTERNAL, False)])
    assert w.kind == "browser_parts" and not w.in_app
    [w] = ways([link("Mirrors", MethodKind.MIRRORS, True)])                           # a list, nothing to transfer
    assert w.kind == "browser"


def test_what_is_said_at_first():
    g = Game("fitgirl", "1", "G", "https://x.test/1", version="1.2", size_bytes=10 * GB)
    g.extra["coop_players"] = 4
    assert summary(g) == "Version 1.2 · 10.0 GB · co-op up to 4"
    assert room(g, 5 * GB) == ("about 21.5 GB with unpacking", True) and room(g, 50 * GB)[1] is False
    assert room(g, None)[1] is False
    assert short_text("one two") == "one two" and short_text("word " * 200).endswith("word…")


@pytest.fixture
def opened(ui, qtbot, monkeypatch):  # noqa: F811
    from ezgd.ui.dialogs import browser
    from ezgd.ui.dialogs.game_details import GameDetailsDialog
    win, core, _ = ui
    log = []
    monkeypatch.setattr(browser, "AVAILABLE", True)
    monkeypatch.setattr(browser, "open_browser_download", lambda a, g, url, label, parent, **k: log.append(("browser", label)))
    monkeypatch.setattr(win.actions, "start_download", lambda p, gid, i, *a, ask=False, **k: log.append(("one", i, ask)))
    monkeypatch.setattr(win.actions, "start_download_set",
                        lambda p, gid, idx, *a, ask=False, **k: log.append(("set", idx, ask)))

    def go(methods, **more):
        g = Game("steamrip", "77", "Ways", "https://steamrip.com/ways/", download_methods=methods, **more)
        core.games.save(g)

        async def same(gid, force=False):
            return core.games.get(gid)
        monkeypatch.setattr(core, "details", same)
        d = GameDetailsDialog(win.actions, GameGroup(g.dedup_key, [g]), win)
        qtbot.addWidget(d)
        d.show()
        qtbot.waitUntil(lambda: bool(d.folds), timeout=10000)
        return d
    return go, log, win


def test_the_button_takes_the_best_and_the_rest_is_folded(opened, qtbot):
    go, log, _ = opened
    d = go([TORRENT, *PARTS, *SITE], description="Text. " * 100)
    assert not d.ways_box.isVisible() and d.about.text().endswith("…")
    d.go.click()
    assert log == [("set", [2, 1, 3], False)] and not d.go.isEnabled() and not d.ways_box.go[0].isEnabled()
    d = go([TORRENT, *PARTS, *SITE])
    d.unfold()
    assert d.ways_box.isVisible()
    assert not [b for b in d.findChildren(QPushButton) if b.text() == "Part 1"]        # hundreds: made when asked for
    next(b for b in d.findChildren(QPushButton) if b.text() == "Show parts").click()
    qtbot.waitUntil(lambda: any(b.text() == "Part 437" for b in d.findChildren(QPushButton)), timeout=5000)
    next(b for b in d.findChildren(QPushButton) if b.text() == "Part 2").click()
    assert log[-1] == ("browser", "DataNodes — G.part002.rar")
    d.ways_box.go[1].click()
    assert log[-1] == ("one", 0, True)                                                 # the torrent, options first


def test_a_site_that_needs_a_click_is_one_click_too(opened):
    go, log, _ = opened
    d = go([link("Buzzheavier", MethodKind.EXTERNAL, False)])
    assert d.go.text() == "Download from SteamRIP" and "here in the app" in d.caption.text() and d.options.isHidden()
    d.go.click()
    assert log == [("browser", "Buzzheavier")] and d.go.isEnabled()


def test_no_room_offers_another_folder(opened, monkeypatch):
    import ezgd.ui.dialogs.game_details as gd
    go, log, _ = opened
    monkeypatch.setattr(gd, "free_room", lambda s: GB)
    d = go([TORRENT], size_bytes=10 * GB)
    next(b for b in d.findChildren(QPushButton) if b.text() == "Choose another folder…").click()
    assert log == [("one", 0, True)]


def test_a_page_without_links_offers_the_site(opened):
    go, _, _ = opened
    d = go([])
    assert d.go.isHidden() and any(b.text() == "Open on SteamRIP" for b in d.findChildren(QPushButton))
