"""What a box over the page says (drawn by menus.py)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable


@dataclass
class Overlay:
    title: str
    text: str = ""
    buttons: list[tuple[str, Callable[[], None], str]] = field(default_factory=list)   # (label, action, kind)
    focus: int = 0
    lines: list[tuple[str, str]] = field(default_factory=list)        # (label, value) facts
    busy: bool = False                                                 # "working…" (no buttons yet)
    cancel: Callable[[], None] | None = None                           # B / Esc
    tag: str = ""
    menu: bool = False                                                 # buttons as a vertical list (a menu)
    notes: list[str] = field(default_factory=list)                     # menu: a second line per entry
    scroll: float = 0.0
    progress: float | None = None                                      # busy with a known amount done (0–1)
    refresh_brain: Callable[[], None] | None = None
    shown_progress: float = 0.0                                        # (animated towards ``progress``)
