"""A part of the core with a job of its own, which works with the others through it."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ezgd.core.app_core import AppCore


class CorePart:
    def __init__(self, core: AppCore):
        self.core = core

    @property
    def library(self):
        return self.core.library

    @property
    def settings(self):
        return self.core.settings

    @property
    def paths(self):
        return self.core.paths

    @property
    def emit(self):
        return self.core.emit
