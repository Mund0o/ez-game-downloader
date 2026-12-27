"""OnlineFix in English: its fixed words by rules, the games' texts from Steam or a translator."""

import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from ezgd.catalog import english
from ezgd.catalog.models import DownloadMethod, Game, MethodKind
from ezgd.catalog.translate import PIECE, pieces
from test_release_fixes import core                               # noqa: F401
from test_ui import ui                                            # noqa: F401

RU = "Готовьтесь: настало время охоты! Вас ждет история."


@pytest.mark.parametrize("ru, en", [
    ("Steam + аккаунт Epic Game Store", "Steam + Epic Games Store account"),
    ("Steam + аккаунт Epic Game Store.", "Steam + Epic Games Store account"),
    ("Steam + аккаунт Epic Game Store + LAN", "Steam + Epic Games Store account + LAN"),
    ("Steam + аккаунт Microsoft + аккаунт Bethesda", "Steam + Microsoft account + Bethesda account"),
    ("Интернет", "Internet"), ("Steam + LAN", "Steam + LAN"), ("Epic Games Store", "Epic Games Store")])
def test_played_through(ru, en):
    assert english.via(ru) == en


def test_titles_links_and_dates():
    assert english.title("Как скачивать с / How to download from Online-Fix Drive?") == "How to download from Online-Fix Drive?"
    assert english.title("FAQ по сайту") == "FAQ about the site"
    assert english.title("Fate/Stay") == "Fate/Stay" and english.title("Игра") == "Игра"
    assert english.link("Скачать готовый клиент с Yandex Disk") == "Ready-made client from Yandex Disk"
    assert english.link("Скачать торрент") == "Torrent"
    assert english.date("03.09.2026") == "3 Sep 2026" and english.date("Soon") == "Soon" and english.date(None) == ""


def test_what_counts_as_russian():
    assert english.is_russian(RU) and english.is_russian("Cyberpunk 2077 — приключенческая ролевая игра")
    assert not english.is_russian("The maker of Тетрис is back with a new game") and not english.is_russian("2077") \
        and not english.is_russian(None)


def test_games_kept_from_before_are_put_right_too():
    g = Game("onlinefix", "1", "Как играть / How to play", "https://x.test/1", extra={"network": "Интернет"},
             download_methods=[DownloadMethod(MethodKind.EXTERNAL, "Скачать лаунчер с Mega.Nz", "https://mega.nz/1"),
                               DownloadMethod(MethodKind.DIRECT, "Pixeldrain — Игра.rar", "https://pixeldrain.com/u/1")])
    back = Game.from_row(g.to_row())
    assert (back.title, back.extra["network"]) == ("How to play", "Internet")
    assert [m.label for m in back.download_methods] == ["Launcher from Mega.Nz", "Pixeldrain — Игра.rar"]


def test_long_texts_go_in_pieces_of_whole_sentences():
    text = "Это предложение. " * 100
    parts = pieces(text)
    assert all(len(p) <= PIECE and p.endswith(".") for p in parts) and " ".join(parts) == text.strip()
    assert all(0 < len(p) <= PIECE for p in pieces("слово " * 300) + pieces("я" * 1000))


def _steam(core, monkeypatch, app, text):  # noqa: F811
    from ezgd.catalog import steamstore
    asked = []

    async def find(items, searches=6):
        asked.append(items)
        return {items[0][0]: {"app": app}}

    async def texts(client, apps):
        return {app: text}
    monkeypatch.setattr(core, "controller_support", find)
    monkeypatch.setattr(steamstore, "descriptions", texts)
    return asked


def _translator(core, monkeypatch, status=200):  # noqa: F811
    sent = []

    async def fetch(url, **k):
        q = parse_qs(urlsplit(url).query)["q"][0]
        sent.append(q)
        body = {"responseData": {"translatedText": f"It&#39;s <{len(q)}>"}, "responseStatus": status}
        return SimpleNamespace(status=200, content=json.dumps(body).encode())
    monkeypatch.setattr(core.client, "fetch", fetch)
    return sent


async def test_the_makers_own_words_are_taken_and_kept(core, monkeypatch):  # noqa: F811
    asked = _steam(core, monkeypatch, 77, "Join the hunt!")
    sent = _translator(core, monkeypatch)
    g = core.games.save(Game("onlinefix", "5", "Hunt", "https://online-fix.me/5", description=RU))
    assert english.description(g) is None
    assert await core.english.description(g.id) == "Join the hunt!" == await core.english.description(g.id)
    assert len(asked) == 1 and not sent
    kept = core.games.get(g.id)
    assert kept.description == RU and english.description(kept) == "Join the hunt!"
    kept.description = RU + " Новое."                                                  # the site wrote a new one
    assert english.description(kept) is None


async def test_what_steam_does_not_have_is_translated_until_there_is_enough(core, monkeypatch):  # noqa: F811
    _steam(core, monkeypatch, None, "")
    sent = _translator(core, monkeypatch)
    g = core.games.save(Game("onlinefix", "6", "DayZavr", "https://online-fix.me/6", description=RU))
    assert await core.english.description(g.id) == f"It's <{len(RU)}>" and sent == [RU]
    sent = _translator(core, monkeypatch, status=429)
    for n in ("7", "8"):
        g = core.games.save(Game("onlinefix", n, "Other", "https://online-fix.me/x", description=RU + n))
        assert await core.english.description(g.id) is None
    assert len(sent) == 1                                                              # not asked again for an hour


@pytest.mark.parametrize("answer, shown", [("In English.", "In English."), (None, RU)])
def test_the_game_window_shows_it(ui, qtbot, monkeypatch, answer, shown):  # noqa: F811
    from ezgd.catalog.models import GameGroup
    from ezgd.ui.dialogs.game_details import GameDetailsDialog
    win, core, _ = ui
    g = core.games.save(Game("onlinefix", "9", "Text", "https://online-fix.me/9", description=RU, download_methods=[]))

    async def same(gid, force=False):
        return core.games.get(gid)

    async def text(gid):
        return answer
    monkeypatch.setattr(core, "details", same)
    monkeypatch.setattr(core.english, "description", text)
    d = GameDetailsDialog(win.actions, GameGroup(g.dedup_key, [g]), win)
    qtbot.addWidget(d)
    d.show()
    qtbot.waitUntil(lambda: bool(d.folds) and d.about.text() == shown, timeout=10000)
