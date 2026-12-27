"""What is popular right now (online-fix.me's own list on its home page), as cards with a heart."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QVBoxLayout, QWidget

from ezgd.catalog.models import GameGroup
from ezgd.ui.widgets.common import Banner
from ezgd.ui.widgets.game_grid import FullGrid
from ezgd.ui.widgets.page_head import Heading


class PopularGames(QWidget):
    opened = Signal(object)

    def __init__(self, actions, parent: QWidget | None = None):
        super().__init__(parent)
        self.actions, self.bridge = actions, actions.bridge
        self._asked = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(14)
        self.heading = Heading("Popular right now", "Press the heart to add one")
        self.heading.title.setToolTip("The “Popular” list on online-fix.me's home page")
        lay.addWidget(self.heading)
        self.problem = Banner("warning")
        self.problem.add_action("Retry", lambda: self.load(force=True), "retry")
        self.problem.hide()
        lay.addWidget(self.problem)
        self.grid = FullGrid(actions.covers, actions.wishes)
        self.grid.activated_group.connect(self.opened.emit)
        lay.addWidget(self.grid)

    def showEvent(self, e) -> None:                                              # noqa: N802
        super().showEvent(e)
        if not self._asked:
            self.load()

    def load(self, force: bool = False) -> None:
        self._asked = True
        self.bridge.call(self.bridge.core.featured(force), self._show, lambda e: self._show(([], None, str(e))), owner=self)

    def reload(self) -> None:
        """What is shown may have changed (a setting): asked again, when it was shown at all."""
        if self._asked:
            self.load()

    def _show(self, result) -> None:
        sections, _fetched_at, error = result
        section = next((s for s in sections if s.key == "popular"), sections[0] if sections else None)
        if section is not None:
            self.grid.set_installed(self.actions.installed_keys)
            self.grid.set_groups([GameGroup(g.dedup_key, [g]) for g in section.games])
        self.problem.setVisible(section is None)
        if section is None:
            self.problem.set_text("The list could not be loaded" + (f": {error}" if error else "."))

    def hide_ids(self, ids: set[str]) -> None:
        self.grid.hide_ids(ids)

    def set_installed(self, keys: set[str]) -> None:
        self.grid.set_installed(keys)

    def set_card_size(self, key: str) -> None:
        self.grid.set_card_size(key)
