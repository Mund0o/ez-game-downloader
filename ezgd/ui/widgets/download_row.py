"""One download in the list: its picture, name, bar and line, what can be done with it, and its details."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPainter
from PySide6.QtWidgets import QFrame, QHBoxLayout, QMenu, QProgressBar, QVBoxLayout, QWidget

from ezgd.ui import theme
from ezgd.ui.dialogs.misc import open_folder, open_url
from ezgd.ui.download_text import ACTIVE, FINISHED, LIVE_BROWSER, browser_line, finished_line, line, unpack_line
from ezgd.ui.icons import icon
from ezgd.ui.widgets.common import button, chip, source_chip, tool
from ezgd.ui.widgets.download_details import DownloadDetails
from ezgd.ui.widgets.picture import GamePicture
from ezgd.ui.widgets.common import ElidedLabel, FitLabel


class DragHandle(QWidget):
    """Six dots to move a download up or down with: with the mouse, or with the arrow keys once it has the focus."""

    dragged = Signal(object)                # the mouse, on the screen
    dropped = Signal()
    stepped = Signal(int)                   # -1: up, 1: down

    def __init__(self):
        super().__init__()
        self.setFixedWidth(20)
        self.setCursor(Qt.SizeVerCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName("Change its place in the list")
        self.setToolTip("Drag to change the order (or use the arrow keys)")
        self._down = self._moved = False

    def paintEvent(self, _e) -> None:                                            # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(theme.CURRENT.text if self.hasFocus() or self._down else theme.CURRENT.muted))
        for x in (6.5, 12.5):
            for y in (-5, 0, 5):
                p.drawEllipse(QPointF(x, self.height() / 2 + y), 1.5, 1.5)
        p.end()

    def mousePressEvent(self, e) -> None:                                        # noqa: N802
        self._down = e.button() == Qt.LeftButton
        self._moved = False
        self.setFocus(Qt.MouseFocusReason)
        self.update()

    def mouseMoveEvent(self, e) -> None:                                         # noqa: N802
        if self._down:
            self._moved = True
            self.dragged.emit(e.globalPosition().toPoint())

    def mouseReleaseEvent(self, _e) -> None:                                     # noqa: N802
        moved, self._down, self._moved = self._moved, False, False
        self.update()
        if moved:
            self.dropped.emit()

    def keyPressEvent(self, e) -> None:                                          # noqa: N802
        if e.key() in (Qt.Key_Up, Qt.Key_Down):
            self.stepped.emit(-1 if e.key() == Qt.Key_Up else 1)
        else:
            super().keyPressEvent(e)


def _set_state(bar: QProgressBar, state: str) -> None:
    if bar.property("state") != state:              # (Qt re-polishes even for an unchanged one)
        bar.setProperty("state", state)
        bar.style().unpolish(bar)
        bar.style().polish(bar)


class _Row(QFrame):
    """What both kinds of rows share: the picture, the name, the line under it and the details below."""

    def __init__(self, page, snap: dict, picture: tuple[int, int]):
        super().__init__()
        self.page, self.snap = page, snap
        self.extraction: dict | None = None
        self.facts: dict = {}
        self.details: DownloadDetails | None = None
        self.outer = QVBoxLayout(self)
        self.outer.setSpacing(0)
        self.top = QHBoxLayout()
        self.top.setSpacing(16)
        self.outer.addLayout(self.top)
        self.picture = GamePicture(page.actions.covers, *picture)
        self.top.addWidget(self.picture)
        self.col = QVBoxLayout()
        self.col.setSpacing(6)
        self.top.addLayout(self.col, 1)
        self.name_row = QHBoxLayout()
        self.name_row.setSpacing(10)
        self.title = FitLabel("", parent=self)
        self.name_row.addWidget(self.title)
        self.info = ElidedLabel("", "muted", self)
        self.btn_more = tool("more", "More", self._menu)

    def set_facts(self, facts: dict) -> None:
        self.facts = facts
        self.update_snap(self.snap)

    def set_extraction(self, state: dict) -> None:
        self.extraction = state
        self.update_snap(self.snap)

    def show_details(self, on: bool) -> None:
        if on and self.details is None:
            self.details = DownloadDetails(self)
            self.details.files_chosen.connect(lambda sel: self.page.choose_files(self.snap["id"], sel))
            self.outer.addWidget(self.details)
        if self.details is not None:
            self.details.setVisible(on)
            if on:
                self.details.setContentsMargins(max(0, self.picture.x() - self.outer.contentsMargins().left()), 0, 0, 0)
                self.details.show_download(self.snap, self.facts)

    def details_open(self) -> bool:
        return self.details is not None and not self.details.isHidden()

    def update_snap(self, snap: dict) -> None:
        self.snap = snap
        self.title.setText(snap["title"])
        self.picture.set_game(snap["title"], self.facts.get("cover"))
        if self.details_open():
            self.details.show_download(snap, self.facts)

    def _menu(self) -> None:
        m, snap, sid, page = QMenu(self), self.snap, self.snap["id"], self.page
        m.addAction("Open folder", lambda: open_folder(snap["dest_dir"]))
        if snap["status"] in FINISHED:
            m.addAction("Hide details" if self.details_open() else "Details",
                        lambda: self.show_details(not self.details_open()))
        if snap["kind"] == "torrent":
            m.addAction("Check the files again", lambda: page.command("recheck", sid))
        if snap["downloaded_bytes"] == 0 and snap["status"] not in ACTIVE:
            m.addAction("Change destination…", lambda: page.change_destination(snap))
        if snap.get("source_url"):
            m.addAction("Open game page", lambda: open_url(snap["source_url"]))
        if snap.get("archive_password"):
            m.addAction("Copy archive password", lambda: QGuiApplication.clipboard().setText(snap["archive_password"]))
        if snap.get("error"):
            m.addAction("Copy error message", lambda: QGuiApplication.clipboard().setText(snap["error"]))
        m.addSeparator()
        m.addAction("Remove from list", lambda: page.remove(snap, False))
        m.addAction("Remove and delete downloaded files…", lambda: page.remove(snap, True))
        m.exec(self.btn_more.mapToGlobal(self.btn_more.rect().bottomLeft()))


class DownloadRow(_Row):
    """A download that is on its way (or did not work: it can be tried again)."""

    def __init__(self, page, snap: dict):
        super().__init__(page, snap, (148, 84))
        self.setProperty("card", True)
        self.outer.setContentsMargins(12, 12, 16, 12)
        self.handle = DragHandle()
        self.handle.dragged.connect(lambda pos: page.drag(self, pos))
        self.handle.dropped.connect(lambda: page.drop(self))
        self.handle.stepped.connect(lambda by: page.step(self, by))
        self.top.insertWidget(0, self.handle)
        self.title.setStyleSheet("font-weight: 700; font-size: 11.5pt;")
        if snap.get("source"):
            self.name_row.addWidget(source_chip(snap["source"]))
        self.name_row.addStretch(1)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setFixedHeight(9)
        self.col.addStretch(1)
        self.col.addLayout(self.name_row)
        self.col.addWidget(self.bar)
        self.col.addWidget(self.info)
        self.col.addStretch(1)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        sid = snap["id"]
        self.btn_pause = button("Pause", "pause", on_click=lambda: page.command("pause", sid))
        self.btn_resume = button("Resume", "play", on_click=lambda: page.command("resume", sid))
        self.btn_first = button("Do this first", on_click=lambda: page.command("first", sid))
        self.btn_retry = button("Try again", "retry", on_click=lambda: page.command("retry", sid))
        self.btn_details = button("Details", on_click=lambda: page.toggle_details(sid))
        self.btn_cancel = tool("close", "Stop this download", self._close)
        for b in (self.btn_pause, self.btn_resume, self.btn_first, self.btn_retry, self.btn_details, self.btn_more,
                  self.btn_cancel):
            buttons.addWidget(b, 0, Qt.AlignVCenter)
        self.top.addLayout(buttons)
        self.update_snap(snap)

    def _close(self) -> None:
        self.page.remove(self.snap, False) if self.snap["status"] in FINISHED else self.page.cancel(self.snap)

    def show_details(self, on: bool) -> None:
        super().show_details(on)
        self.btn_details.setText("Less" if on else "Details")

    def update_snap(self, snap: dict) -> None:
        super().update_snap(snap)
        s = snap["status"]
        self.bar.setValue(int(snap["progress"] * 1000))
        _set_state(self.bar, {"failed": "error", "cancelled": "error", "paused": "paused", "queued": "paused"}.get(s, ""))
        text = line(snap, self.extraction)
        self.info.setText(text)
        style = f"color: {theme.CURRENT.danger};" if s == "failed" else ""
        if self.info.styleSheet() != style:
            self.info.setStyleSheet(style)
        self.handle.setEnabled(s not in FINISHED)
        for b, on in ((self.btn_pause, s in ACTIVE), (self.btn_resume, s == "paused"), (self.btn_first, s == "queued"),
                      (self.btn_retry, s in ("failed", "cancelled"))):
            if b.isHidden() == on:
                b.setVisible(on)


class FinishedRow(_Row):
    """A download that is done: small, with the way to its game."""

    def __init__(self, page, snap: dict):
        super().__init__(page, snap, (92, 52))
        self.setObjectName("plain")
        self.outer.setContentsMargins(0, 8, 0, 8)
        self.title.setStyleSheet("font-weight: 600;")
        self.name_row.addStretch(1)
        self.info.setProperty("role", "small")
        self.col.setSpacing(2)
        self.col.addStretch(1)
        self.col.addLayout(self.name_row)
        self.col.addWidget(self.info)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setFixedHeight(6)
        self.bar.hide()
        self.col.addWidget(self.bar)
        self.col.addStretch(1)
        self.btn_open = button("Open", on_click=lambda: page.open_game(self))
        self.top.addWidget(self.btn_more, 0, Qt.AlignVCenter)
        self.top.addWidget(self.btn_open, 0, Qt.AlignVCenter)
        self.update_snap(snap)

    def update_snap(self, snap: dict) -> None:
        super().update_snap(snap)
        x = self.extraction
        self.info.setText(unpack_line(x) or finished_line(self.facts))
        running = bool(x) and x["status"] == "running"
        if running:
            self.bar.setValue(int(x["progress"] * 1000))
        if self.bar.isHidden() == running:
            self.bar.setVisible(running)
        self.btn_open.setToolTip("Show it in your Library" if self.facts.get("entry") else "Open its folder")


class BrowserRow(QFrame):
    """One transfer done by the in-app browser (after the user's check and click). It cannot go on after the app was
    closed, and its place in the list is the browser's."""

    def __init__(self, page, snap: dict):
        super().__init__()
        self.page, self.did = page, snap["id"]
        self.setProperty("card", True)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 12, 16, 12)
        lay.setSpacing(16)
        col = QVBoxLayout()
        col.setSpacing(6)
        top = QHBoxLayout()
        top.setSpacing(10)
        self.name = FitLabel(snap["game"] or snap["name"], parent=self)
        self.name.setStyleSheet("font-weight: 700; font-size: 11.5pt;")
        top.addWidget(self.name)
        via = chip(f"{snap['host']}, in-app browser", theme.CURRENT.muted)
        via.setToolTip("Started from a site's own download button. It can be paused and resumed while the app is open, but "
                       "cannot continue after the app was closed.")
        top.addWidget(via)
        top.addStretch(1)
        col.addLayout(top)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(9)
        col.addWidget(self.bar)
        self.info = ElidedLabel("", "muted", self)
        col.addWidget(self.info)
        lay.addLayout(col, 1)
        self.pause_btn = button("Pause", "pause", on_click=self._toggle)
        self.folder_btn = button("Show file", "folder", on_click=lambda: open_folder(Path(self.snap["path"]).parent))
        self.cancel_btn = tool("close", "Stop this download", lambda: self.page.browser().cancel(self.did))
        self.remove_btn = tool("close", "Remove from this list (the file stays)",
                               lambda: self.page.browser().remove(self.did))
        for b in (self.pause_btn, self.folder_btn, self.cancel_btn, self.remove_btn):
            lay.addWidget(b, 0, Qt.AlignVCenter)
        self.update_snap(snap)

    def update_snap(self, s: dict) -> None:
        self.snap = s
        total, got = s["total"], s["received"]
        self.setToolTip(s["name"])
        self.bar.setValue(int(got * 1000 / total) if total else (1000 if s["state"] == "completed" else 0))
        _set_state(self.bar, {"completed": "done", "cancelled": "error", "paused": "paused", "queued": "paused",
                              "failed": "error"}.get(s["state"], ""))
        self.info.setText(browser_line(s))
        running, paused = s["state"] in LIVE_BROWSER, s["state"] == "paused"
        for b, on in ((self.pause_btn, running), (self.cancel_btn, running), (self.remove_btn, not running),
                      (self.folder_btn, s["state"] == "completed")):
            if b.isHidden() == on:
                b.setVisible(on)
        if self.pause_btn.text() != ("Resume" if paused else "Pause"):
            self.pause_btn.setText("Resume" if paused else "Pause")
            self.pause_btn.setIcon(icon("play" if paused else "pause", theme.CURRENT.text))

    def _toggle(self) -> None:
        m = self.page.browser()
        (m.resume if self.snap["state"] == "paused" else m.pause)(self.did)
