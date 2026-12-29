"""Fewer windows on the way to a download: "Download" starts it at once with the usual folder, the options window opens
only when there is something to decide, and the game page goes once the download is on its way."""
import pytest

from ezgd.catalog.models import DownloadMethod, Game, GameGroup, MethodKind
from ezgd.sources.base import ManualActionRequired
from test_ui import ui  # noqa: F401  (the fixture)

GB = 1024 ** 3


@pytest.fixture
def page(ui, qtbot, monkeypatch, tmp_path):  # noqa: F811
    """A game page with one direct link; what was asked and started is recorded, nothing is transferred."""
    from ezgd.ui.dialogs.download_options import DownloadOptionsDialog
    from ezgd.ui.dialogs.game_details import GameDetailsDialog
    win, core, _ = ui
    (tmp_path / "games").mkdir()
    log = {"asked": [], "started": [], "prepared": [], "answer": DownloadOptionsDialog.Accepted, "error": None,
           "prep": {"token": "t", "kind": "http", "name": "Game.zip", "size": 1000, "checksum": None, "files": [],
                    "title": "Direct Game", "source": "steamrip", "method": "Host", "password": None,
                    "install_size": 1150, "install_size_guessed": True}}

    async def prepare(gid, index):
        log["prepared"].append(index)
        if log["error"]:
            raise log["error"]
        return dict(log["prep"])

    async def start(token, dest, **k):
        log["started"].append((dest, k))
        return {"title": "Direct Game"}

    async def same(gid, force=False):
        return core.games.get(gid)
    monkeypatch.setattr(core, "prepare_download", prepare)
    monkeypatch.setattr(core, "start_prepared", start)
    monkeypatch.setattr(core, "details", same)
    monkeypatch.setattr(DownloadOptionsDialog, "exec", lambda self: (log["asked"].append(self.prep), log["answer"])[1])
    monkeypatch.setattr(win.actions, "download_added", type("S", (), {"emit": lambda *a: None})())

    def open_page(names=("Game.zip",), size=1000):
        g = Game("steamrip", "900", "Direct Game", "https://steamrip.com/direct-game/", download_methods=[
            DownloadMethod(MethodKind.DIRECT, f"Host — {n}", f"https://host.example/{n}", host="host.example",
                           supported=True, file_name=n, size_bytes=size) for n in names])
        g.details_checked_at = 1e12
        core.games.save(g)
        dlg = GameDetailsDialog(win.actions, GameGroup(g.dedup_key, [g]), win)
        qtbot.addWidget(dlg)
        dlg.show()
        qtbot.waitUntil(lambda: dlg.best is not None, timeout=10000)
        assert dlg.go.text() == "Download from SteamRIP"
        return dlg, dlg.go, dlg.options
    return log, open_page, win, tmp_path


def test_download_starts_without_another_window_and_the_page_closes(page, qtbot):
    log, open_page, _, tmp = page
    dlg, go, _ = open_page()
    go.click()
    go.click()                                    # an impatient second click
    qtbot.waitUntil(lambda: not dlg.isVisible(), timeout=5000)
    assert log["asked"] == [] and log["prepared"] == [0]
    [(dest, k)] = log["started"]
    assert dest == str(tmp / "games" / "Direct Game")
    assert k["extract_dest"] == dest and k["auto_extract"] is True and k["selected_files"] is None


def test_the_options_are_one_click_away_and_cancel_keeps_the_page(page, qtbot):
    log, open_page, *_ = page
    dlg, go, options = open_page()
    log["answer"] = 0
    options.click()
    qtbot.waitUntil(lambda: len(log["asked"]) == 1, timeout=5000)
    qtbot.waitUntil(lambda: go.isEnabled() and options.isEnabled(), timeout=5000)
    assert dlg.isVisible() and not log["started"]


@pytest.mark.parametrize("why", ["no_room", "tight", "folder_missing", "optional_files"])
def test_it_asks_when_there_is_something_to_decide(page, qtbot, monkeypatch, why):
    import ezgd.ui.dialogs.download_options as opts
    log, open_page, _, tmp = page
    if why == "no_room":
        monkeypatch.setattr(opts, "free_space", lambda p: 500)
    elif why == "tight":
        monkeypatch.setattr(opts, "free_space", lambda p: 1500)      # the download fits, the installed game may not
    elif why == "folder_missing":
        (tmp / "games").rmdir()                                      # its drive is not connected
    else:
        log["prep"]["files"] = [{"index": 0, "path": "Game/fg-01.bin", "size": 900},
                                {"index": 1, "path": "Game/fg-optional-bonus.bin", "size": 100}]
    _, go, _ = open_page()
    go.click()
    qtbot.waitUntil(lambda: len(log["asked"]) == 1 and len(log["started"]) == 1, timeout=5000)


def test_ordinary_torrent_files_are_not_a_question(page, qtbot):
    log, open_page, *_ = page
    log["prep"].update(kind="torrent", files=[{"index": 0, "path": "PEAK/PEAK.part1.rar", "size": 500},
                                              {"index": 1, "path": "PEAK/Selectively Yours.rar", "size": 500}])
    dlg, go, _ = open_page()
    go.click()
    qtbot.waitUntil(lambda: not dlg.isVisible(), timeout=5000)
    assert log["asked"] == [] and log["started"][0][1]["selected_files"] is None


def test_all_parts_are_checked_against_the_room_together(page, qtbot, monkeypatch):
    import ezgd.ui.dialogs.download_options as opts
    log, open_page, *_ = page
    names = [f"Game.part{i}.rar" for i in (1, 2, 3)]
    monkeypatch.setattr(opts, "free_space", lambda p: 100 * GB)
    dlg, go, _ = open_page(names)
    go.click()
    qtbot.waitUntil(lambda: not dlg.isVisible(), timeout=5000)
    assert log["asked"] == [] and len(log["started"]) == 3
    monkeypatch.setattr(opts, "free_space", lambda p: 2500)          # room for two parts, not for three
    _, go, _ = open_page(names)
    go.click()
    qtbot.waitUntil(lambda: len(log["asked"]) == 1, timeout=5000)
    assert log["asked"][0]["size"] == 3000 and 3440 < log["asked"][0]["install_size"] <= 3450


def test_an_error_keeps_the_page_and_its_button(page, qtbot):
    log, open_page, *_ = page
    log["error"] = RuntimeError("the site did not answer")
    dlg, go, _ = open_page()
    go.click()
    qtbot.waitUntil(lambda: log["prepared"] == [0] and go.isEnabled(), timeout=5000)
    assert dlg.isVisible() and not log["started"]


@pytest.mark.parametrize("built_in", [True, False])
def test_a_link_that_needs_a_browser_goes_straight_to_it(page, qtbot, monkeypatch, built_in):
    from ezgd.ui.dialogs import browser
    log, open_page, win, _ = page
    opened, asked = [], []
    monkeypatch.setattr(browser, "AVAILABLE", built_in)
    monkeypatch.setattr(browser, "open_browser_download", lambda a, g, url, label, parent, **k: opened.append((url, k)))
    monkeypatch.setattr(win.actions, "manual", lambda parent, why, url: asked.append(url))
    log["error"] = ManualActionRequired("Sign in first", "https://host.example/check")
    dlg, go, _ = open_page()
    go.click()
    qtbot.waitUntil(lambda: bool(opened or asked), timeout=5000)
    if built_in:
        assert opened == [("https://host.example/check", {"method_url": "https://host.example/Game.zip"})] and not asked
    else:
        assert asked == ["https://host.example/check"] and not opened
    assert dlg.isVisible()


@pytest.mark.parametrize("name,closes", [("Game.zip", True), ("Game.part1.rar", False)])
# noqa: F811
def test_the_page_goes_after_a_browser_download_unless_parts_are_left(ui, qtbot, monkeypatch, name, closes):
    from types import SimpleNamespace
    from PySide6.QtWidgets import QDialog
    from ezgd.ui.dialogs import browser
    if not browser.AVAILABLE:
        pytest.skip("Qt WebEngine not installed")
    win, core, _ = ui
    g = Game("steamrip", "901", "Browser Game", "https://steamrip.com/browser-game/")
    core.games.save(g)
    called = []

    class Page(QDialog):
        def download_started(self):
            called.append("closed")
            self.accept()

        def activateWindow(self):             # noqa: N802
            called.append("focus")
    p = Page(win)
    qtbot.addWidget(p)
    p.show()
    dlg = browser.BrowserDownloadDialog(win.actions, g, "about:blank", "Host", win)
    dlg.opened_over = p
    dlg.show()
    dlg.download_started(SimpleNamespace(name=name, queued=False, state="downloading"))
    qtbot.waitUntil(lambda: bool(called), timeout=5000)
    assert called == (["closed"] if closes else ["focus"]) and p.isVisible() is not closes
    dlg.started.clear()
    dlg.close()


@pytest.mark.parametrize("room,asks", [(10_000, False), (1500, True), (500, True)])
@pytest.mark.parametrize("parts", [1, 3])
def test_couch_mode_asks_only_when_there_is_something_to_decide(monkeypatch, tmp_path, room, asks, parts):
    """The full-screen version of the same rule (one file, and a set whose parts need the room together)."""
    from types import SimpleNamespace
    from ezgd.ui.couch import download_rules, start_download
    (tmp_path / "games").mkdir()
    size = 1000 // parts
    started, shown = [], []

    def call(result, done, failed=None, owner=None):
        done(result)
    core = SimpleNamespace(
        prepare_download=lambda gid,
                           i: {"token": str(i), "title": "Couch Game", "name": "f", "size": size, "method": "m",
                               "install_size": size, "install_size_guessed": True},
        start_prepared=lambda token, dest, **k: started.append((token, dest)) or {"title": "Couch Game"})
    w = SimpleNamespace(
        bridge=SimpleNamespace(call=call, core=core), toasts=SimpleNamespace(show=lambda *a: None),
        menus=SimpleNamespace(busy=lambda *a: None, close=lambda: None, message=lambda *a: pytest.fail(str(a)),
                              show=lambda title, text, buttons, lines: shown.append([b[0] for b in buttons])),
        actions=SimpleNamespace(settings={"install_dir": str(tmp_path / "games")},
                                download_added=SimpleNamespace(emit=lambda s: None)))
    monkeypatch.setattr(download_rules, "free_space", lambda p: room)
    game = SimpleNamespace(id="g", title="Couch Game", source="steamrip",
                           download_methods=[SimpleNamespace(size_bytes=size)] * parts)
    if parts == 1:
        start_download.start_download(w, game, 0)
    else:
        start_download.start_download_set(w, game, list(range(parts)), "Host")
    assert bool(shown) is asks and len(started) == (0 if asks else parts)
    if asks:
        assert (len(shown[0]) == 1) is (room == 500)          # no room at all: only Cancel
