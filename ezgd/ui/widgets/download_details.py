"""Everything there is to know about one download: what "Details" opens under its row. A number that is not known is
left out, not guessed."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QFrame, QGridLayout, QHBoxLayout, QHeaderView, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
                               QWidget)

from ezgd.core.fsutil import format_bytes
from ezgd.ui import theme
from ezgd.ui.download_text import ACTIVE, short_speed
from ezgd.ui.widgets.common import button, label
from ezgd.ui.widgets.common import ElidedLabel

VERIFICATION_TEXT = {"pieces": "Every piece checked", "verified": "Checked against the site's checksum",
                     "mismatch": "Damaged file, deleted", "none": "The site gives no checksum to check against"}


def facts_of(snap: dict, facts: dict) -> list[tuple[str, str]]:
    """The facts of a download that are really known, as (name, value)."""
    torrent, s = snap["kind"] == "torrent", snap["status"]
    out = [("Comes from", theme.source_name(snap["source"]) if snap.get("source") else "Added by you"),
           ("Kind", "Torrent" if torrent else "Direct download")]
    if torrent and (s in ACTIVE or snap.get("status_detail") == "Seeding"):
        out.append(("Connected to", f"{snap['peers']} people, {snap['seeds']} with all of it"))
    if snap.get("average"):
        out.append(("Average speed", short_speed(snap["average"])))
    if snap.get("fastest"):
        out.append(("Fastest", short_speed(snap["fastest"])))
    if snap.get("upload_speed"):
        out.append(("Uploading", short_speed(snap["upload_speed"])))
    if facts.get("unpack") and s != "completed":
        out.append(("Space to unpack", f"about {format_bytes(facts['unpack'])}"))
    if s != "completed":
        can = True if torrent else snap.get("resumable")
        if can is not None:
            out.append(("Can continue if it stops", "Yes" if can else "No, it would start over"))
    else:
        out.append(("Checked", VERIFICATION_TEXT.get(snap["verification"], snap["verification"])))
    if snap.get("hash_failures"):
        out.append(("Damaged pieces", f"{snap['hash_failures']}, downloaded again"))
    if snap.get("archive_password"):
        out.append(("Archive password", f"{snap['archive_password']} (entered for you)"))
    out.append(("Saved in", snap["dest_dir"]))
    if snap.get("filename"):
        out.append(("File", snap["filename"]))
    if torrent and snap.get("info_hash"):
        out.append(("Info hash", snap["info_hash"]))
    return out


class DownloadDetails(QFrame):
    files_chosen = Signal(object)                    # the chosen file numbers, None: all of them

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("plain")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 12, 0, 2)
        lay.setSpacing(10)
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(28)
        self.grid.setVerticalSpacing(7)
        for c in (1, 3):
            self.grid.setColumnStretch(c, 1)
        lay.addLayout(self.grid)
        self.values: dict[str, ElidedLabel] = {}
        self.files = QTreeWidget()
        self.files.setHeaderLabels(["File", "Size", "Progress"])
        self.files.setRootIsDecorated(False)
        self.files.header().setSectionResizeMode(0, QHeaderView.Stretch)
        lay.addWidget(self.files)
        row = QHBoxLayout()
        self.apply_btn = button("Apply file selection", "check", on_click=self._apply)
        row.addWidget(self.apply_btn)
        row.addStretch(1)
        lay.addLayout(row)

    def show_download(self, snap: dict, facts: dict) -> None:
        items = facts_of(snap, facts)
        if [k for k, _ in items] != list(self.values):
            while self.grid.count():
                w = self.grid.takeAt(0).widget()
                w.hide()
                w.deleteLater()
            self.values = {}
            for i, (name, _v) in enumerate(items):
                n, v = label(name, "muted"), ElidedLabel("", parent=self)
                v.setTextInteractionFlags(Qt.TextSelectableByMouse)
                self.grid.addWidget(n, i // 2, i % 2 * 2)
                self.grid.addWidget(v, i // 2, i % 2 * 2 + 1)
                self.values[name] = v
        for name, value in items:
            if self.values[name].full_text() != value:
                self.values[name].setText(value)
        self._show_files(snap)

    def _show_files(self, snap: dict) -> None:
        files = snap.get("files") or []
        shown = snap["kind"] == "torrent" and bool(files)
        self.files.setVisible(shown)
        self.apply_btn.setVisible(shown and snap["status"] not in ("cancelled", "completed"))
        if not shown:
            return
        if self.files.topLevelItemCount() != len(files):
            self.files.clear()
            for f in files:
                it = QTreeWidgetItem([f["path"], format_bytes(f["size"]), ""])
                it.setData(0, Qt.UserRole, f["index"])
                it.setCheckState(0, Qt.Checked if f.get("priority", 4) else Qt.Unchecked)
                self.files.addTopLevelItem(it)
            self.files.setFixedHeight(min(230, 34 + 26 * len(files)))
        for i, f in enumerate(files):
            text = f"{f.get('progress', 0) * 100:.0f}%" if f.get("priority", 4) else "skipped"
            it = self.files.topLevelItem(i)
            if it.text(2) != text:
                it.setText(2, text)

    def chosen(self) -> list[int]:
        items = [self.files.topLevelItem(i) for i in range(self.files.topLevelItemCount())]
        return [it.data(0, Qt.UserRole) for it in items if it.checkState(0) == Qt.Checked]

    def _apply(self) -> None:
        sel = self.chosen()
        self.files_chosen.emit(None if len(sel) == self.files.topLevelItemCount() else sel)
