"""OnlineFix writes in Russian and in English, often on the same page. What it says in fixed words is put into English
here, by rules; a game's own text is looked up elsewhere (core.in_english) and kept with the game."""

from __future__ import annotations

import re
from datetime import datetime

_CYRILLIC = re.compile(r"[Ѐ-ӿ]")
_LETTER = re.compile(r"[^\W\d_]")
_ACCOUNT = re.compile(r"аккаунт\s+([^+,]+?)(?=\s*(?:[+,]|\.?$))", re.I)

_NOTICE = [                       # seen in closed guides (2026-10-09)
    ("Руководство закрыто", "The guide is closed"), ("используйте версию от", "use the version from"),
    ("бесплатная игра по сети более невозможна", "free online play is no longer possible"),
    ("покупайте игру", "buy the game"), (" и ", " and ")]
_VIA = [("Интернет", "Internet"), ("Локальная сеть", "LAN"), (" и ", " and "), (" или ", " or "),
        (r"Epic (?:Games? )?Store\b", "Epic Games Store")]
_LINKS = [("Скачать готовый клиент с", "Ready-made client from"), ("Скачать лаунчер с", "Launcher from"),
          ("Скачать торрент", "Torrent"), ("Скачать с", "Download from"), ("Скачать", "Download"),
          ("Ссылка более недоступна", "Link no longer available"), ("Лаунчер", "Launcher"), ("Торрент", "Torrent")]
_TITLES = {"FAQ по сайту": "FAQ about the site"}


def is_russian(text: str | None) -> bool:
    """Mostly Cyrillic — an English text with a Russian name in it is not."""
    text = text or ""
    return len(_CYRILLIC.findall(text)) > 0.3 * len(_LETTER.findall(text)) > 0


def _words(text: str, rules) -> str:
    for ru, en in rules:
        text = re.sub(ru, en, text, flags=re.I)
    return text


def notice(text: str) -> str:
    """Why a guide was closed; only that it was, when it says something new."""
    out = _words(text, _NOTICE)
    return "The guide is closed." if _CYRILLIC.search(out) else out


def via(text: str) -> str:
    """"Steam + аккаунт Nacon" → "Steam + Nacon account" """
    return _words(_ACCOUNT.sub(lambda m: f"{m.group(1).strip()} account", text), _VIA).rstrip(". ")


def link(text: str) -> str:
    return _words(text, _LINKS)


def title(text: str) -> str:
    """The site's own posts have both: "Как скачивать … / How to download …"."""
    if not _CYRILLIC.search(text):
        return text
    if text in _TITLES:
        return _TITLES[text]
    ru, slash, en = text.partition(" / ")
    return en.strip() if slash and en.strip() and _CYRILLIC.search(ru) and not _CYRILLIC.search(en) else text


def tidy(game):
    """Everything about an OnlineFix game that has fixed words, in place."""
    if game.source != "onlinefix":
        return game
    game.title = title(game.title)
    for key, how in (("network", via), ("closed_notice", notice)):
        if isinstance(game.extra.get(key), str):
            game.extra[key] = how(game.extra[key])
    for m in game.download_methods or []:
        if _CYRILLIC.search(m.label):
            host, dash, file = m.label.partition(" — ")          # (the file keeps its name)
            m.label = link(host) + dash + file
    return game


def description(game) -> str | None:
    """The game's text in English; None: it is Russian and nobody has put it into English yet."""
    text = game.description or ""
    if not is_russian(text):
        return text
    known = game.extra.get("english") or {}
    return known.get("text") if known.get("of") == text else None


def date(text: str | None) -> str:
    """"03.09.2026" is the third of September: "3 Sep 2026"."""
    try:
        d = datetime.strptime(text or "", "%d.%m.%Y")
    except ValueError:
        return text or ""
    return f"{d.day} {('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')[d.month - 1]} {d.year}"
