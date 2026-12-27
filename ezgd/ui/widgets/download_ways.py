"""The other ways to download a game, folded away under its one Download button."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from ezgd.core.fsutil import format_bytes
from ezgd.downloads.ways import Way
from ezgd.ui.icons import icon
from ezgd.ui.widgets.common import button, card, hline, label, tool


def way_text(w: Way) -> str:
    """"3 parts, 21.0 GB, in the app" """
    n = len(w.indices)
    size = format_bytes(w.size) if w.size else ""
    how = {"parts": "in the app", "torrent": "in the app", "direct": "in the app",
           "browser": "needs a click on the site", "browser_parts": "each part needs a click on the site"}[w.kind]
    return ", ".join(x for x in ("only the fix, not the game" if w.extra else "", f"{n} parts" if n > 1 else "", size,
                                 how) if x)


class Fold(QPushButton):
    """A line that opens and closes what is under it."""

    def __init__(self, text: str, box: QWidget, parent: QWidget | None = None):
        super().__init__(text, parent)
        self.box = box
        self.setObjectName("fold")
        self.setCheckable(True)
        self.toggled.connect(self._show)
        self._show(False)

    def _show(self, on: bool) -> None:
        self.box.setVisible(on)
        self.setIcon(icon("up" if on else "down", gap=6))


class WaysBox(QWidget):
    chosen = Signal(object, bool)              # Way, whether its options are asked for first
    part = Signal(int, bool)                   # one link, whether in the user's own browser
    imported = Signal()

    def __init__(self, ways: list[Way], tips: dict[int, str], best: Way | None, built_in: bool,
                 parent: QWidget | None = None):
        """``best``: what the Download button does. ``built_in``: the app has a browser of its own."""
        super().__init__(parent)
        self.setObjectName("plain")
        self.tips, self.built_in = tips, built_in
        self.go: list[QWidget] = []             # off while a download is being prepared
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        frame, self.rows = card(margins=(16, 8, 12, 8), spacing=0)
        lay.addWidget(frame)
        for w in ways:
            if w is not best:
                self._way(w)
        if best is not None and not best.in_app and best.kind == "browser" and built_in:
            row = self._row("Your own browser", "opens the page outside the app")
            row.addWidget(button("Open in browser", "external", on_click=lambda: self.part.emit(best.indices[0], True)))
        if not any(w.in_app for w in ways):
            row = self._row("Already have the file?", "the app checks and unpacks it, and puts it in your Library")
            row.addWidget(button("Import downloaded file…", "folder", on_click=self.imported.emit))
        self.empty = self.rows.count() == 0

    def _row(self, name: str, text: str, tip: str = "") -> QHBoxLayout:
        if self.rows.count():
            self.rows.addWidget(hline())
        row = QHBoxLayout()
        row.setContentsMargins(0, 7, 0, 7)
        row.setSpacing(6)
        col = QVBoxLayout()
        col.setSpacing(1)
        head = label(name, wrap=True)
        head.setStyleSheet("font-weight: 650;")
        col.addWidget(head)
        small = label(text[:1].upper() + text[1:], "small", wrap=True)
        for x in (head, small):
            x.setToolTip(tip)
        col.addWidget(small)
        row.addLayout(col, 1)
        self.rows.addLayout(row)
        return row

    def _way(self, w: Way) -> None:
        row = self._row(w.name, way_text(w), self.tips.get(w.indices[0], ""))
        if w.kind == "browser_parts":
            parts = self._parts(w)
            fold = Fold("Show parts", parts)
            fold.toggled.connect(lambda on: fold.setText("Hide parts" if on else "Show parts"))
            row.addWidget(fold)
            self.rows.addWidget(parts)
        elif w.in_app:
            go = button("Download", "download", on_click=lambda: self.chosen.emit(w, False))
            options = tool("folder", "Choose the folder and files first", lambda: self.chosen.emit(w, True))
            options.setAccessibleName(f"Download options: {w.name}")
            self.go += [go, options]
            row.addWidget(go)
            row.addWidget(options)
        else:
            i = w.indices[0]
            if self.built_in:
                row.addWidget(button("Download", "download", on_click=lambda: self.chosen.emit(w, False)))
                row.addWidget(tool("external", "Open in your own browser", lambda: self.part.emit(i, True)))
            else:
                row.addWidget(button("Open in browser", "external", on_click=lambda: self.part.emit(i, True)))

    def _parts(self, w: Way) -> QWidget:
        """The buttons are made when they are asked for: a page can have hundreds of them."""
        me = self

        class Parts(QWidget):
            made = False

            def showEvent(self, e) -> None:                                      # noqa: N802
                if not self.made:
                    self.made = True
                    grid = QGridLayout(self)
                    grid.setContentsMargins(0, 2, 0, 10)
                    grid.setSpacing(6)
                    for n, i in enumerate(w.indices):
                        grid.addWidget(button(f"Part {n + 1}", None, None, me.tips.get(i),
                                              lambda i=i: me.part.emit(i, not me.built_in)), n // 8, n % 8)
                super().showEvent(e)
        box = Parts()
        box.setObjectName("plain")
        return box

    def set_enabled(self, on: bool) -> None:
        for b in self.go:
            b.setEnabled(on)
