"""Downloads: how fast it goes and why, everything on its way in the order it is done, and what is finished."""

from __future__ import annotations

import logging
import time

from PySide6.QtCore import QEvent, QPoint, Qt, QTimer, Signal
from PySide6.QtWidgets import (QButtonGroup, QFileDialog, QHBoxLayout, QMessageBox, QPushButton, QScrollArea, QVBoxLayout,
                               QWidget)

from ezgd.core.fsutil import format_bytes
from ezgd.ui import theme
from ezgd.ui.dialogs.misc import open_folder
from ezgd.ui.download_text import ACTIVE, CLEARED, FINISHED, LIVE_BROWSER, main_download, month_line, short_speed
from ezgd.ui.icons import icon
from ezgd.ui.widgets.common import EmptyState, button, card, label
from ezgd.ui.widgets.download_row import BrowserRow, DownloadRow, FinishedRow
from ezgd.ui.widgets.page_head import GAP, SIDE, PageHead
from ezgd.ui.widgets.speed_box import SpeedBox

log = logging.getLogger(__name__)

FILTERS = [("all", "All"), ("active", "Active"), ("queued", "Queued"), ("paused", "Paused"), ("finished", "Finished")]
FINISHED_SHOWN = 6                      # of the finished ones, until "Show all" is pressed


def matches_filter(snap: dict, key: str) -> bool:
    s = snap["status"]
    return {"all": True, "active": s in ACTIVE, "queued": s == "queued", "paused": s == "paused",
            "finished": s in FINISHED}[key]


class DownloadsPage(QWidget):
    changed = Signal()                  # what the sidebar's box shows may be another download now

    def __init__(self, actions, parent=None):
        super().__init__(parent)
        self.actions = actions
        self.bridge = actions.bridge
        self.rows: dict[int, DownloadRow | FinishedRow] = {}
        self.browser_rows: dict[int, BrowserRow] = {}
        self.extractions: dict[int, dict] = {}
        self.order: list[int] = []                 # the unfinished ones, first to last
        self.filter_key = "all"
        self.summary_now: dict = {}
        self._moving = False                       # dragged, or a move is on its way to the core
        self._all_finished = False
        self._facts_asked: set[int] = set()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.head = PageHead("Downloads")
        self.summary = self.head.note()
        self.all_btn = self.head.add(button("Pause all", "pause", on_click=self._all))
        self.cancel_btn = self.head.add(button("Cancel all", "close", on_click=self._cancel_all))
        self.head.add(button("Add download", "plus", "primary", on_click=lambda: self.actions.add_download_dialog(self)))
        outer.addWidget(self.head)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(SIDE, 0, SIDE, 18)
        lay.setSpacing(GAP)
        self.speeds = SpeedBox()
        self.concurrency, self.limit = self.speeds.concurrency, self.speeds.limit
        self.speeds.at_once_picked.connect(lambda n: self._set("max_concurrent_downloads", n))
        self.speeds.limit_picked.connect(self._limit_picked)
        self.speeds.when_done_picked.connect(self._when_done)
        self.speeds.keep_on.connect(lambda: self._when_done("nothing"))
        self.speeds.start_now.connect(lambda: self.bridge.call(self.bridge.core.downloads.start_now()))
        lay.addWidget(self.speeds)

        bar = QHBoxLayout()
        bar.setSpacing(10)
        self.filter_group = QButtonGroup(self)
        self.filter_buttons: dict[str, QPushButton] = {}
        for key, text in FILTERS:
            b = QPushButton(text)
            b.setProperty("variant", "chip")
            b.setCheckable(True)
            b.setChecked(key == "all")
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, k=key: self.set_filter(k))
            self.filter_group.addButton(b)
            self.filter_buttons[key] = b
            bar.addWidget(b)
        bar.addStretch(1)
        self.month = label("", "small")
        bar.addWidget(self.month)
        self.clear_btn = button("Clear finished", variant="ghost", on_click=self._clear_finished,
                                tooltip="Finished and cancelled downloads leave this list. Your files and games stay.")
        bar.addWidget(self.clear_btn)
        lay.addLayout(bar)

        self.browser_box = QVBoxLayout()           # transfers of the in-app browser: running, or just done
        self.browser_box.setSpacing(GAP)
        lay.addLayout(self.browser_box)
        self.list = QVBoxLayout()
        self.list.setSpacing(GAP)
        lay.addLayout(self.list)
        self.empty = EmptyState("download", "No downloads yet")
        lay.addWidget(self.empty)
        self.finished_card, fl = card(margins=(18, 16, 18, 10), spacing=0)
        fl.addWidget(label("Finished", "h2"))
        fl.addSpacing(6)
        self.finished = QVBoxLayout()
        self.finished.setSpacing(0)
        fl.addLayout(self.finished)
        self.more_btn = button("", variant="ghost", on_click=self._show_all_finished)
        fl.addWidget(self.more_btn, 0, Qt.AlignLeft)
        lay.addWidget(self.finished_card)
        lay.addStretch(1)
        self.scroll.setWidget(body)
        outer.addWidget(self.scroll, 1)
        self.body = body
        actions.browser_downloads_changed.connect(self.refresh_browser)
        body.installEventFilter(self)
        self._arrange()

    # ------------------------------------------------------- browser downloads
    def browser(self):
        from ezgd.ui.dialogs import browser
        return browser.manager(self.actions)

    def refresh_browser(self) -> None:
        m = self.browser()
        snaps = {s["id"]: s for s in (m.snapshots() if m else [])}
        for did in [d for d in self.browser_rows if d not in snaps]:
            row = self.browser_rows.pop(did)
            row.hide()
            row.deleteLater()
        for did, s in snaps.items():
            row = self.browser_rows.get(did)
            if row is None:
                row = self.browser_rows[did] = BrowserRow(self, s)
                self.browser_box.insertWidget(0, row)
            else:
                row.update_snap(s)
        self._show_wanted()
        self._head_text()
        self.changed.emit()

    # -------------------------------------------------------------- settings
    def load_settings(self, s: dict) -> None:
        self.speeds.load_settings(s)

    def _set(self, key: str, value) -> None:
        self.bridge.call(self.bridge.core.set_setting(key, value))

    def _limit_picked(self, kbps: int) -> None:
        for key in ("http_speed_limit_kbps", "torrent_download_limit_kbps"):
            self._set(key, kbps)

    def _when_done(self, what: str) -> None:
        self.bridge.call(self.bridge.core.when_done.choose(what), None,
                         lambda e: self.actions.fail("That was not possible", e), owner=self)

    # ----------------------------------------------------------------- data
    def load_all(self) -> None:
        self.bridge.call(self.bridge.core.downloads_snapshot(), self._load_all, owner=self)

    def _load_all(self, snaps: list[dict]) -> None:
        for s in snaps:
            self.upsert(s, arrange=False)
        self._arrange()
        self.changed.emit()

    def upsert(self, snap: dict, arrange: bool = True) -> None:
        tid, row = snap["id"], self.rows.get(snap["id"])
        before = row.snap["status"] if row is not None else None
        kind = FinishedRow if snap["status"] == "completed" else DownloadRow
        if row is not None and type(row) is kind:
            row.update_snap(snap)
        else:
            opened = row is not None and row.details_open()
            facts = row.facts if row is not None else {}
            if row is not None:
                row.hide()
                row.deleteLater()
            row = self.rows[tid] = kind(self, snap)
            row.set_facts(facts)
            if tid in self.extractions:
                row.set_extraction(self.extractions[tid])
            if opened:
                row.show_details(True)
        if before != snap["status"]:                 # (new, or something else now: every other update moves nothing)
            self.refresh_facts([tid])
            if arrange:
                self._arrange()
                self.changed.emit()

    def removed(self, tid: int) -> None:
        row = self.rows.pop(tid, None)
        if row is not None:
            row.hide()
            row.deleteLater()
        self.extractions.pop(tid, None)
        self._arrange()
        self.changed.emit()

    def extraction(self, state: dict) -> None:
        did = state.get("download_id")
        if did is None:
            return
        self.extractions[did] = state
        if did in self.rows:
            self.rows[did].set_extraction(state)
        if state["status"] != "running":
            self.refresh_facts([did])
        self.changed.emit()

    def refresh_facts(self, ids: list[int] | None = None) -> None:
        """The pictures and what became of each game (all of them: the Library changed). Asked for together."""
        first = not self._facts_asked
        self._facts_asked.update(self.rows if ids is None else ids)
        if first and self._facts_asked:
            QTimer.singleShot(0, self, self._ask_facts)

    def _ask_facts(self) -> None:
        ids, self._facts_asked = list(self._facts_asked), set()

        def got(facts: dict) -> None:
            for tid, f in facts.items():
                if tid in self.rows and self.rows[tid].facts != f:
                    self.rows[tid].set_facts(f)
        self.bridge.call(self.bridge.core.download_facts.of(ids), got, owner=self)

    def set_summary(self, summary: dict) -> None:
        self.summary_now = summary
        self._head_text()

    def show_overview(self, o: dict) -> None:
        """The core's look at all of it, once a second."""
        self.free = o.get("free")
        self.speeds.show_overview(o)
        text = month_line(o["month_bytes"], o["month_since"])
        if self.month.text() != text:
            self.month.setText(text)
        if not self._moving and o["order"] != self.order:
            self.order = list(o["order"])
            self._arrange()
        self._head_text()

    free: int | None = None

    def _head_text(self) -> None:
        s = self.summary_now
        waiting = [r.snap for r in self.rows.values() if r.snap["status"] not in FINISHED]
        n = self._on_the_way()
        parts = [f"{n} on the way" if n else "Nothing on the way"]
        if self.free is not None:
            parts.append(f"{format_bytes(self.free)} free")
        if s.get("upload"):
            parts.append(f"sharing {short_speed(s['upload'])}")
        if s.get("torrent_error"):
            parts.append(f"torrents: {s['torrent_error']}")
        text = ", ".join(parts)
        if self.summary.full_text() != text:
            self.summary.setText(text)
        self.all_btn.setVisible(bool(waiting))
        self.cancel_btn.setVisible(bool(n))
        resume = bool(waiting) and all(x["status"] == "paused" for x in waiting)
        if self.all_btn.text() != ("Resume all" if resume else "Pause all"):
            self.all_btn.setText("Resume all" if resume else "Pause all")
            self.all_btn.setIcon(icon("play" if resume else "pause", theme.CURRENT.text))

    def _on_the_way(self) -> int:
        return (sum(1 for r in self.rows.values() if r.snap["status"] not in FINISHED)
                + sum(1 for r in self.browser_rows.values() if r.snap["state"] in LIVE_BROWSER))

    def _cancel_all(self) -> None:
        n = self._on_the_way()
        if not n:
            return
        r = QMessageBox.question(self, "Cancel all downloads",
                                 f"Cancel {'the download' if n == 1 else f'all {n} downloads'}? What was downloaded so far "
                                 "is deleted. Finished downloads and your games stay.",
                                 QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if r != QMessageBox.Yes:
            return
        if (m := self.browser()) is not None:
            m.cancel_running()
        self.bridge.call(self.bridge.core.download_list.cancel_all(), None,
                         lambda e: self.actions.fail("Could not cancel them all", e), owner=self)

    def _clear_finished(self) -> None:
        if (m := self.browser()) is not None:
            m.clear_finished()
        self.bridge.call(self.bridge.core.download_list.clear_finished(), None,
                         lambda e: self.actions.fail("Could not clear the list", e), owner=self)

    def _all(self) -> None:
        core = self.bridge.core
        self.bridge.call(core.resume_all() if self.all_btn.text() == "Resume all" else core.pause_all())

    def main_download(self) -> dict | None:
        """The one the sidebar's box shows."""
        return main_download(self.order, {i: r.snap for i, r in self.rows.items()},
                             [r.snap for r in self.browser_rows.values()], self.extractions)

    # ------------------------------------------------------------- the list
    def in_order(self) -> list[int]:
        """The rows of the upper list: what is unfinished in its order, then what did not work, newest first."""
        place = {tid: n for n, tid in enumerate(self.order)}
        big = [(tid, r) for tid, r in self.rows.items() if isinstance(r, DownloadRow)]
        return [tid for tid, r in sorted(big, key=lambda x: (x[1].snap["status"] in FINISHED,
                                                              place.get(x[0], len(place)) if x[1].snap["status"]
                                                              not in FINISHED else 0,
                                                              x[0] if x[1].snap["status"] not in FINISHED else -x[0]))]

    def _put(self, box: QVBoxLayout, rows: list[QWidget]) -> None:
        if [box.itemAt(i).widget() for i in range(box.count())] == rows:
            return
        while box.count():
            box.takeAt(0)
        for r in rows:
            box.addWidget(r)

    def _arrange(self) -> None:
        self._put(self.list, [self.rows[i] for i in self.in_order()])
        done = [r for r in self.rows.values() if isinstance(r, FinishedRow)]
        done.sort(key=lambda r: -(r.snap.get("completed_at") or r.snap["id"]))
        self._put(self.finished, done)
        self._show_wanted()
        self._head_text()

    def _show_wanted(self) -> None:
        """What the chosen filter lets through."""
        key, any_shown = self.filter_key, False

        def show(w: QWidget, on: bool) -> None:
            if w.isHidden() == on:
                w.setVisible(on)
        for row in self.rows.values():
            if isinstance(row, DownloadRow):
                on = matches_filter(row.snap, key)
                show(row, on)
                any_shown |= on
        for row in self.browser_rows.values():
            s = {"downloading": "downloading", "queued": "queued", "paused": "paused"}.get(row.snap["state"], "completed")
            on = matches_filter({"status": s}, key)
            show(row, on)
            any_shown |= on
        done = [self.finished.itemAt(i).widget() for i in range(self.finished.count())]
        finished = bool(done) and key in ("all", "finished")
        for n, row in enumerate(done):
            show(row, self._all_finished or n < FINISHED_SHOWN)
        show(self.finished_card, finished)
        show(self.clear_btn, any(r.snap["status"] in CLEARED for r in self.rows.values())
             or any(r.snap["state"] in CLEARED for r in self.browser_rows.values()))
        show(self.more_btn, len(done) > FINISHED_SHOWN and not self._all_finished)
        self.more_btn.setText(f"Show all {len(done)}")
        show(self.empty, not any_shown and not finished)
        if not self.rows and not self.browser_rows:
            self.empty.set("No downloads yet", "Open a game and press Download, or use “Add download” for a magnet link, "
                                               "a .torrent file or a direct link.")
        else:
            self.empty.set("Nothing here right now")

    def _show_all_finished(self) -> None:
        self._all_finished = True
        self._show_wanted()

    def set_filter(self, key: str) -> None:
        self.filter_key = key
        self.filter_buttons[key].setChecked(True)
        self._show_wanted()

    # ----------------------------------------------------- another place in the list
    def _movable(self) -> list[int]:
        return [i for i in self.in_order() if self.rows[i].snap["status"] not in FINISHED]

    def drag(self, row: DownloadRow, pos: QPoint) -> None:
        """The row follows the mouse from place to place; it is moved for real when it is let go."""
        self._moving = True
        self.scroll.ensureVisible(0, self.body.mapFromGlobal(pos).y(), 0, 40)
        ids, tid = self._movable(), row.snap["id"]
        y = self.body.mapFromGlobal(pos).y()
        others = [i for i in ids if i != tid]
        to = sum(1 for i in others if not self.rows[i].isHidden() and self.rows[i].geometry().center().y() < y)
        shown = [i for i in others if not self.rows[i].isHidden()]
        to = others.index(shown[to]) if to < len(shown) else len(others)      # (a filter hides some of them)
        order = others[:to] + [tid] + others[to:]
        if order != ids:
            self.order = order
            self._arrange()

    def drop(self, row: DownloadRow) -> None:
        self._move(row.snap["id"], self._movable().index(row.snap["id"]))

    def step(self, row: DownloadRow, by: int) -> None:
        ids, tid = self._movable(), row.snap["id"]
        to = max(0, min(len(ids) - 1, ids.index(tid) + by))
        if ids.index(tid) == to:
            return
        ids.remove(tid)
        ids.insert(to, tid)
        self.order = ids
        self._arrange()
        self.scroll.ensureWidgetVisible(row, 0, 20)
        self._move(tid, to)

    def _move(self, tid: int, to: int) -> None:
        self._moving = True

        def over(_r=None) -> None:
            self._moving = False

        def failed(e) -> None:
            over()
            self.actions.fail("Could not move it", e)
        self.bridge.call(self.bridge.core.download_command("move", tid, to), over, failed, owner=self)

    # -------------------------------------------------------------- actions
    def command(self, name: str, tid: int, *args) -> None:
        self.bridge.call(self.bridge.core.download_command(name, tid, *args), None,
                         lambda e: self.actions.fail(f"Could not {name.replace('_', ' ')}", e))

    def cancel(self, snap: dict) -> None:
        r = QMessageBox.question(self, "Cancel download",
                                 f"Cancel “{snap['title']}”? The partially downloaded data will be deleted.")
        if r == QMessageBox.Yes:
            self.command("cancel", snap["id"], True)

    def remove(self, snap: dict, delete_files: bool) -> None:
        if delete_files:
            target = snap["dest_dir"] + ("/" + snap["filename"] if snap.get("filename") else "")
            r = QMessageBox.warning(self, "Delete downloaded files",
                                    f"Remove “{snap['title']}” and permanently delete its downloaded files?\n\n"
                                    f"{target}\n\nOnly this download's own file/folder is deleted.",
                                    QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
            if r != QMessageBox.Yes:
                return
        self.bridge.call(self.bridge.core.download_command("remove", snap["id"], delete_files), None,
                         lambda e: self.actions.fail("Could not remove", e))

    def change_destination(self, snap: dict) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose destination", snap["dest_dir"])
        if d:
            self.command("change_destination", snap["id"], d)

    def choose_files(self, tid: int, selected: list[int] | None) -> None:
        if selected is not None and not selected:
            self.actions.toasts.show("Select at least one file", kind="warning")
            return
        self.command("set_files", tid, selected)
        self.actions.toasts.show("File selection updated", kind="success")

    def open_game(self, row: FinishedRow) -> None:
        entry = row.facts.get("entry")
        if entry:
            self.actions.navigate.emit(f"library:{entry}")
        else:
            open_folder(row.snap["dest_dir"])

    # -------------------------------------------------------------- details
    def toggle_details(self, tid: int) -> None:
        self.open_details(tid, not self.rows[tid].details_open())

    def open_details(self, tid: int, on: bool = True) -> None:
        """One at a time: opening one closes the others."""
        for i, row in self.rows.items():
            if i == tid or row.details_open():
                row.show_details(on and i == tid)

    def show_download(self, now: dict | None) -> None:
        """From the sidebar's box: this one, with everything there is to know."""
        tid = (now or {}).get("id")
        row = self.rows.get(tid) if tid else self.browser_rows.get((now or {}).get("browser"))
        if row is None:
            return
        self.set_filter("all")
        if tid:
            self.open_details(tid)
        self.body.layout().activate()
        self.scroll.ensureWidgetVisible(row, 0, 30)

    # ------------------------------------------------------------- the log
    def showEvent(self, e) -> None:                          # noqa: N802
        super().showEvent(e)
        self._opened_at = time.perf_counter()                 # logged with its first paint (see eventFilter)

    def eventFilter(self, obj, e) -> bool:                    # noqa: N802
        if e.type() == QEvent.Paint and getattr(self, "_opened_at", None) is not None:
            t, self._opened_at = self._opened_at, None
            QTimer.singleShot(0, self, lambda t=t: self._log_opened(t))    # (after this paint is done)
        return False

    def _log_opened(self, t: float) -> None:
        """One line per visit to the page — its size and how long it took to show (a friend's "it lags")."""
        counts: dict[str, int] = {}
        for row in self.rows.values():
            st = row.snap.get("status", "?")
            counts[st] = counts.get(st, 0) + 1
        shown = sum(1 for row in self.rows.values() if not row.isHidden())
        log.info("Downloads page opened: %d download(s) (%s; %d shown, filter %s), %d in-app browser — drawn in %d ms",
                 len(self.rows), ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "none", shown,
                 self.filter_key, len(self.browser_rows), (time.perf_counter() - t) * 1000)
