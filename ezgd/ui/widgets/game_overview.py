"""A Library game at a glance: how it runs, how much it was played, its save backups, fixes, files and your notes."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QPlainTextEdit, QSizePolicy, QVBoxLayout, QWidget

from ezgd.core.fsutil import format_bytes
from ezgd.library import updates
from ezgd.ui import theme
from ezgd.ui.dialogs.misc import open_folder
from ezgd.ui.widgets.common import (ElidedLabel, button, card, chip, clear_now, label, relative_time, set_chip, tool)
from ezgd.ui.widgets.setting_rows import Switch

TWO_COLUMNS = 620                               # px: from this width on, the boxes stand next to each other
ALWAYS_ON = ("protonfixes", "runtime")          # part of how every game starts: not counted as fixes


def short_time(seconds: int) -> str:
    if seconds < 60:
        return "0 min"
    h, m = divmod(int(seconds) // 60, 60)
    return f"{h} h {m} min" if h else f"{m} min"


def home_path(path: str | None) -> str:
    """"~/Games/Hades" """
    if not path:
        return ""
    home = str(Path.home())
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


def value_row(name: str, value: str, tip: str = "") -> tuple[QHBoxLayout, ElidedLabel]:
    row = QHBoxLayout()
    row.setSpacing(16)
    row.addWidget(label(name, "muted"))
    v = ElidedLabel(value)
    v.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
    v.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    if tip:
        v.setToolTip(tip)
    row.addWidget(v, 1)
    return row, v


def version_text(release: dict) -> str:
    """"1150, up to date" """
    have = release.get("version")
    if not have:
        return ""
    return f"{have}, " + {updates.CURRENT: "up to date", updates.UPDATE: f"{release.get('latest')} is out",
                          updates.DIFFERENT: f"the page lists {release.get('latest')}"}.get(release.get("status"),
                                                                                           "not checked yet")


class NoteBox(QPlainTextEdit):
    """Saved by itself: shortly after typing, and when it goes away."""

    changed = Signal(str)

    def __init__(self, text: str):
        super().__init__(text)
        self.setPlaceholderText("Anything you want to remember about this game")
        self.setAccessibleName("Notes")
        self.setTabChangesFocus(True)
        self.setFixedHeight(68)
        self._saved = text
        self._timer = QTimer(self, singleShot=True, interval=900)
        self._timer.timeout.connect(self.flush)
        self.textChanged.connect(self._timer.start)

    def flush(self) -> None:
        self._timer.stop()
        if self.toPlainText() != self._saved:
            self._saved = self.toPlainText()
            self.changed.emit(self._saved)

    def focusOutEvent(self, e) -> None:                                          # noqa: N802
        self.flush()
        super().focusOutEvent(e)

    def hideEvent(self, e) -> None:                                              # noqa: N802
        self.flush()
        super().hideEvent(e)


class GameOverview(QWidget):
    configure = Signal()
    check_update = Signal()
    backup = Signal()
    all_backups = Signal()
    open_fixes = Signal()
    fix_switched = Signal(str, bool)
    note_changed = Signal(str)

    def __init__(self, e, auto_backup: bool, note_from_app: str = ""):
        super().__init__()
        self._auto = auto_backup
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(12)
        self._columns = 0
        self.boxes = [self._runs(e), self._activity(e), self._saves(), self._fixes(e), self._files(e),
                      self._notes(e, note_from_app)]
        self._arrange(2)

    # ------------------------------------------------------------ boxes
    @staticmethod
    def _box(title: str, *beside) -> tuple[QWidget, QVBoxLayout]:
        c, lay = card(margins=(18, 14, 18, 16), spacing=10)
        head = QHBoxLayout()
        head.setSpacing(8)
        t = label(title, "h2")
        t.setMinimumHeight(34)
        head.addWidget(t, 1)
        for w in beside:
            head.addWidget(w, 0, Qt.AlignVCenter)
        lay.addLayout(head)
        return c, lay

    def _runs(self, e) -> QWidget:
        c, lay = self._box("How it runs", button("Configure", "settings", on_click=self.configure.emit))
        lay.addLayout(value_row("Starts with", Path(e.executable).name if e.executable else "Not chosen yet",
                                e.executable or "")[0])
        row, self.runner = value_row("Runs with", "Looking…" if e.executable else "Choose what starts first")
        lay.addLayout(row)
        rel = e.release or {}
        row, _v = value_row("Version", version_text(rel) or ("Checked by itself" if e.game_id else "You imported this one"),
                            updates.describe(rel) if rel.get("version") else "")
        if e.game_id:
            row.addWidget(tool("refresh", "Look for a newer version now", on_click=self.check_update.emit,
                               color=theme.CURRENT.muted))
        lay.addLayout(row)
        self.check = QVBoxLayout()
        lay.addLayout(self.check)
        lay.addStretch(1)
        return c

    def _activity(self, e) -> QWidget:
        c, lay = self._box("Activity")
        numbers = QHBoxLayout()
        numbers.setSpacing(34)
        for value, what in ((short_time(e.playtime_seconds or 0), "played"),
                            (str(e.play_count or 0), "time started" if e.play_count == 1 else "times started")):
            col = QVBoxLayout()
            col.setSpacing(0)
            col.addWidget(label(value, "number"))
            col.addWidget(label(what, "small"))
            numbers.addLayout(col)
        numbers.addStretch(1)
        lay.addLayout(numbers)
        if (e.play_count or 0) > 1 and (e.playtime_seconds or 0) >= 60:
            lay.addLayout(value_row("Usual session", short_time(round(e.playtime_seconds / e.play_count)))[0])
        lay.addStretch(1)
        return c

    def _saves(self) -> QWidget:
        self.backup_btn = button("Back up now", "save", on_click=self.backup.emit)
        self.backup_btn.hide()
        c, lay = self._box("Save backups", self.backup_btn)
        self.saves = label("The game keeps its saves itself.", "muted", wrap=True)
        lay.addWidget(self.saves)
        self.backups_btn = button("Show all", "folder", on_click=self.all_backups.emit)
        self.backups_btn.hide()
        lay.addWidget(self.backups_btn, 0, Qt.AlignLeft)
        lay.addStretch(1)
        return c

    def _fixes(self, e) -> QWidget:
        self.fix_chip = chip("", theme.CURRENT.muted)
        self.fix_chip.hide()
        self.fixes_btn = button("All fixes", "wrench", tooltip="Everything that can help this game run",
                                on_click=self.open_fixes.emit)
        self.fixes_btn.setEnabled(bool(e.executable))
        c, lay = self._box("Fixes", self.fix_chip, self.fixes_btn)
        self.fix_rows = QVBoxLayout()
        self.fix_rows.setSpacing(10)
        self.fix_rows.addWidget(label("Looking…" if e.executable else "Choose what starts first.", "muted"))
        lay.addLayout(self.fix_rows)
        lay.addStretch(1)
        return c

    def _files(self, e) -> QWidget:
        where = e.install_path or e.download_path
        b = button("Open folder", "folder", on_click=lambda: open_folder(where))
        b.setEnabled(bool(where))
        c, lay = self._box("Files", b)
        lay.addLayout(value_row("Game" if e.install_path else "Download", home_path(where) or "No folder yet", where or "")[0])
        lay.addLayout(value_row("Came from", theme.source_name(e.source) if e.source else "Your computer")[0])
        lay.addStretch(1)
        return c

    def _notes(self, e, from_app: str) -> QWidget:
        c, lay = self._box("Notes")
        self.note = NoteBox(e.note)
        self.note.changed.connect(self.note_changed.emit)
        lay.addWidget(self.note)
        if from_app:
            lay.addWidget(label(from_app, "small", wrap=True))
        lay.addStretch(1)
        return c

    # ------------------------------------------------------------ what arrives later
    def show_runner(self, text: str) -> None:
        self.runner.setText(text)
        self.runner.setToolTip(text)

    def show_check(self, text: str, color: str) -> None:
        clear_now(self.check)
        self.check.addWidget(chip(text, color), 0, Qt.AlignLeft)

    def show_saves(self, r: dict) -> None:
        backups = r.get("backups") or []
        self.backup_btn.setVisible(bool(r.get("has_prefix")))
        self.backups_btn.setVisible(bool(backups))
        if backups:
            many = f"{len(backups)} backups" if len(backups) != 1 else "1 backup"
            text = f"{many}, the newest {relative_time(backups[0]['created'])} ({format_bytes(backups[0]['bytes'])})."
        else:
            text = "None yet."
        text += " Your saves are backed up by themselves after you play." if self._auto and not backups else \
            "" if self._auto else " Backing up by itself is off in Settings."
        self.saves.setText(text)

    def show_fixes(self, items: list[dict]) -> None:
        """The ones that are on and the ones we would switch on, each with its switch."""
        items = [i for i in items if i["key"] not in ALWAYS_ON]
        on = [i for i in items if i["enabled"]]
        wanted = [i for i in items if i["recommended"] and not i["enabled"]]
        self.fix_chip.setVisible(bool(on or wanted))
        if wanted:
            set_chip(self.fix_chip, f"{len(wanted)} recommended", theme.CURRENT.warning)
        elif on:
            set_chip(self.fix_chip, f"{len(on)} on", theme.CURRENT.success)
        clear_now(self.fix_rows)
        for i in (wanted + on)[:3]:
            row = QHBoxLayout()
            row.setSpacing(12)
            col = QVBoxLayout()
            col.setSpacing(1)
            name = ElidedLabel(i["title"])
            name.setStyleSheet("font-weight: 600;")
            about = ElidedLabel(i.get("description") or "", "small")
            for w in (name, about):
                w.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
                w.setToolTip(i.get("description") or "")
                col.addWidget(w)
            row.addLayout(col, 1)
            s = Switch()
            s.setAccessibleName(i["title"])
            s.setChecked(i["enabled"])
            s.setEnabled(i["enabled"] or i.get("available", True))
            s.toggled.connect(lambda v, key=i["key"]: self.fix_switched.emit(key, v))
            row.addWidget(s, 0, Qt.AlignVCenter)
            self.fix_rows.addLayout(row)
        more = len(wanted) + len(on) - 3
        if more > 0:
            self.fix_rows.addWidget(label(f"and {more} more", "small"))
        if not on and not wanted:
            self.fix_rows.addWidget(label("None needed.", "muted"))

    # ------------------------------------------------------------ layout
    def _arrange(self, columns: int) -> None:
        if columns == self._columns:
            return
        self._columns = columns
        for i, b in enumerate(self.boxes):
            self.grid.addWidget(b, i // columns, i % columns)
        for c in range(2):
            self.grid.setColumnStretch(c, 1 if c < columns else 0)

    def resizeEvent(self, e) -> None:                                            # noqa: N802
        super().resizeEvent(e)
        self._arrange(2 if self.width() >= TWO_COLUMNS else 1)
