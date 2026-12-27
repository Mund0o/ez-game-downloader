"""What a game's page says about it: the few things that matter for the choice, and the rest for who wants to know."""

from __future__ import annotations

import re
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QGridLayout, QWidget

from ezgd.catalog import english
from ezgd.catalog.models import Game
from ezgd.core.fsutil import format_bytes, free_space, install_estimate
from ezgd.ui.widgets.common import label, relative_time

SHORT = 230                     # letters of the description that are shown at first


def players(g: Game) -> str:
    """"co-op up to 4" """
    modes = []
    if g.extra.get("coop_players"):
        modes.append(f"co-op up to {g.extra['coop_players']}")
    if g.extra.get("multiplayer_players"):
        modes.append(f"multiplayer up to {g.extra['multiplayer_players']}")
    return ", ".join(modes or g.extra.get("modes") or [])


def summary(g: Game) -> str:
    """The line under the name."""
    version = g.version or ""
    if re.match(r"\d", version):
        version = f"Version {version}"
    return " · ".join(x for x in (version, format_bytes(g.size_bytes) if g.size_bytes else g.size_text, players(g)) if x)


def free_room(settings: dict) -> int | None:
    where = usual_folder(settings)
    try:
        return free_space(Path(where)) if where else None
    except OSError:
        return None


def usual_folder(settings: dict) -> str:
    return settings.get("install_dir" if settings.get("downloads_in_game_folder", True) else "download_dir") or ""


def room(g: Game, free: int | None) -> tuple[str, bool]:
    """(how much room it takes, "about 34 GB with unpacking"; whether that is more than there is)"""
    est = install_estimate(g, g.size_bytes)
    if not g.size_bytes or not est["install_size"]:
        return "", False
    need = g.size_bytes + est["install_size"]
    about = "about " if est["install_size_guessed"] else ""
    return f"{about}{format_bytes(need)} with unpacking", free is not None and need > free


def short_text(text: str) -> str:
    """The beginning, up to the end of a word."""
    text = " ".join(text.split())
    return text if len(text) <= SHORT + 40 else text[:SHORT].rsplit(" ", 1)[0].rstrip(" ,.;:–—-") + "…"


def facts(g: Game, free: int | None, password: str | None) -> list[tuple[str, str]]:
    e = g.extra
    needs, _ = room(g, free)
    rows = [("Version", g.version), ("Size", g.size_text),
            ("Room needed", needs + (f", you have {format_bytes(free)}" if free is not None else "") if needs else ""),
            ("After install", e.get("installed_size") or e.get("original_size")), ("Install time", e.get("install_time")),
            ("Players", players(g) or e.get("multiplayer")), ("Play via", e.get("network")),
            ("Servers", "Plays on official servers" if e.get("official_servers") else ""),
            ("Languages", e.get("languages")), ("Platform", ", ".join(g.platforms)), ("Developer", e.get("developer")),
            ("Release date", english.date(g.release_date)), ("Uploaded", e.get("uploaded")),
            ("Released by", e.get("released_by") or e.get("release_group")), ("Repack", e.get("repack_by")),
            ("Archive password", password), ("Steam App ID", g.steam_app_id),
            ("Page checked", relative_time(g.details_checked_at) if g.details_checked_at else ""),
            ("SHA-256", e.get("sha256")), ("CRC32", e.get("crc32"))]
    return [(k, str(v)) for k, v in rows if v]


class FactsTable(QWidget):
    """Name and value in two columns; long values get a line of their own."""

    def __init__(self, rows: list[tuple[str, str]], parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("plain")
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(7)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        short = [r for r in rows if len(r[1]) <= 44]
        half = (len(short) + 1) // 2
        for n, (name, value) in enumerate(short):
            self._put(grid, n % half, 2 * (n // half), name, value)
        for n, (name, value) in enumerate(r for r in rows if len(r[1]) > 44):
            self._put(grid, half + n, 0, name, value, 3)

    @staticmethod
    def _put(grid, row: int, col: int, name: str, value: str, span: int = 1) -> None:
        grid.addWidget(label(name, "muted"), row, col, Qt.AlignTop)
        grid.addWidget(label(value, wrap=True, selectable=True), row, col + 1, 1, span, Qt.AlignTop)
