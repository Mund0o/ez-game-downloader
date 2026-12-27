"""The bar at the bottom of the window while the computer is about to turn itself off — on every page."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QWidget

from ezgd.ui.widgets.common import button, label
from ezgd.ui.widgets.speed_box import countdown_text


class CountdownBar(QFrame):
    keep_on = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setProperty("banner", "info")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 9, 12, 9)
        self.text = label("", wrap=True)
        self.text.setStyleSheet("font-weight: 600;")
        lay.addWidget(self.text, 1)
        lay.addWidget(button("Cancel", variant="primary", on_click=self.keep_on.emit))
        self.hide()

    def show_state(self, state: dict, wanted: bool = True) -> None:
        """``wanted``: False on the page that says it already."""
        on = wanted and state["seconds"] is not None
        if on:
            self.text.setText(countdown_text(state))
        if self.isHidden() == on:
            self.setVisible(on)
