"""A part of couch mode with a job of its own. It works with the others through the window (``self.w``)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QObject

if TYPE_CHECKING:
    from ezgd.ui.couch.window import CouchWindow


class CouchPart(QObject):
    """(A QObject owned by the window: its timers and answers end with the window.)"""

    def __init__(self, w: CouchWindow):
        super().__init__(w)
        self.w = w

    @property
    def actions(self):
        return self.w.actions

    @property
    def bridge(self):
        return self.w.bridge

    def drop_caches(self) -> None:
        """What it has drawn ahead goes: the size, the scale or the colours changed."""

    def shut(self) -> None:
        """Couch mode is closing: its timers stop."""
