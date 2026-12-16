"""Live per-game Steam Input status and a shareable, controller-only report."""

from pathlib import Path

from PySide6.QtCore import QStandardPaths, QTimer, Qt
from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QHBoxLayout, QPlainTextEdit, QVBoxLayout

from ezgd.library import controller_log
from ezgd.ui.dialogs.misc import open_folder
from ezgd.ui.widgets.common import button, label


def download_folder() -> Path:
    path = QStandardPaths.writableLocation(QStandardPaths.DownloadLocation)
    return Path(path) if path else Path.home() / "Downloads"


class ControllerDialog(QDialog):
    def __init__(self, actions, entry, parent=None):
        super().__init__(parent)
        self.actions = actions
        self.entry = entry
        self.setWindowTitle(f"Controller diagnostics — {entry.title}")
        self.resize(710, 550)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 18)
        lay.setSpacing(10)
        self.summary = label("Checking controllers…", "h2", wrap=True)
        lay.addWidget(self.summary)
        self.hint = label("", wrap=True)
        lay.addWidget(self.hint)
        lay.addWidget(label("Controller profile for this game", "h3"))
        row = QHBoxLayout()
        lay.addLayout(row)
        self.profile = QComboBox()
        for key, text in (("auto", "Automatic"), ("steam", "Steam gamepad"), ("native", "Native input")):
            self.profile.addItem(text, key)
        self.layout_choice = QComboBox()
        self.layout_choice.setMinimumContentsLength(18)
        self.layout_choice.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.apply = button("Save profile", on_click=self._apply)
        self.profile_help = label("", "muted", wrap=True)
        row.addWidget(self.profile)
        row.addWidget(self.layout_choice, 1)
        row.addWidget(self.apply)
        lay.addWidget(self.profile_help)
        self.profile.currentIndexChanged.connect(self._profile_changed)
        self.loaded_profile = False
        self.profile.setEnabled(False)
        self.layout_choice.setEnabled(False)
        self.apply.setEnabled(False)
        lay.addWidget(label("Report preview", "h3"))
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        lay.addWidget(self.preview, 1)
        lay.addWidget(label("Only the text above is shared when you send it. No button presses, names, paths or "
                            "raw game logs. Nothing is uploaded.", "muted", wrap=True))
        self.note = label("", wrap=True, selectable=True)
        self.note.setTextFormat(Qt.PlainText)
        lay.addWidget(self.note)
        row = QHBoxLayout()
        lay.addLayout(row)
        self.copy = button("Copy report", on_click=self._copy)
        self.save = button("Save report", variant="primary", on_click=self._save)
        self.show_file = button("Show in folder", on_click=lambda: open_folder(self.saved))
        self.show_file.hide()
        for b in (self.copy, self.save):
            b.setEnabled(False)
            row.addWidget(b)
        row.addWidget(self.show_file)
        row.addStretch()
        row.addWidget(button("Close", on_click=self.accept))
        self.refresh = QTimer(self)
        self.refresh.setInterval(2000)
        self.refresh.timeout.connect(self._check)
        self.finished.connect(lambda _: self.refresh.stop())
        self.pending = False
        self._check()
        self.refresh.start()

    def _profile_changed(self):
        mode = self.profile.currentData()
        self.layout_choice.setVisible(mode == "steam")
        self.profile_help.setText({
            "auto": "Use the default layout for the connected controller.",
            "native": "Leave Steam’s layout alone. The app will not force or retry a layout.",
            "steam": "Use a Steam shortcut’s layout even for third-party pads. Set its bindings in Steam."
        }[mode])

    def _apply(self):
        def done(_):
            self.note.setText("Profile saved for the next launch.")
            self._check()

        def failed(error):
            self.note.setText(str(error))
            self.apply.setEnabled(True)

        self.apply.setEnabled(False)
        self.actions.bridge.call(self.actions.core.library_call(
            "set_controller_profile", self.entry.id, self.profile.currentData(), self.layout_choice.currentData()
        ), done, failed, owner=self)

    def _check(self):
        if self.pending:
            return
        self.pending = True
        self.actions.bridge.call(self.actions.core.library_call("controller_status", self.entry.id),
                                 self._loaded, self._error, owner=self)

    def _error(self, error):
        self.pending = False
        self.summary.setText("Could not check the controller")
        self.hint.setText(str(error))

    def _loaded(self, status):
        self.pending = False
        self.summary.setText(f"Steam {'running' if status['steam'] else 'offline'}   ·   "
                             f"Virtual gamepads {status['pads']}   ·   "
                             f"Matching shortcuts {status['own']}")
        self.hint.setText(controller_log.guidance(status))
        if not self.loaded_profile:
            self.loaded_profile = True
            self.profile.setCurrentIndex(self.profile.findData(status["profile"]))
            self.layout_choice.addItem("This game’s shortcut", None)
            for appid, title in status["options"]:
                self.layout_choice.addItem(f"{title} ({appid})", appid)
                if appid == status["preferred"]:
                    self.layout_choice.setCurrentIndex(self.layout_choice.count() - 1)
            self._profile_changed()
        for widget in (self.apply, self.profile, self.layout_choice):
            widget.setEnabled(not status["running"])
            widget.setToolTip("Close the game to change its profile." if status["running"] else "")
        text = controller_log.report(status)
        if self.preview.toPlainText() != text:
            bar = self.preview.verticalScrollBar()
            bottom = bar.value() == bar.maximum()
            pos = bar.value()
            self.preview.setPlainText(text)
            bar.setValue(bar.maximum() if bottom else pos)
        self.copy.setEnabled(True)
        self.save.setEnabled(True)

    def _copy(self):
        QApplication.clipboard().setText(self.preview.toPlainText())
        self.note.setText("Copied. Paste the report into your message and mention what stopped working.")

    def _save(self):
        try:
            self.saved = controller_log.save_report(download_folder(), self.preview.toPlainText())
        except OSError as exc:
            self.note.setText(f"Could not save the report. Try Copy report. {exc}")
            return
        self.note.setText(f"Attach this file to your message\n{self.saved}")
        self.show_file.show()
