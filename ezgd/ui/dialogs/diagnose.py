"""Debugging assistant window: what happened, the most likely cause (with the log lines that prove it) and the
fix — or an honest "no fix under Proton" / "nothing found"."""

from __future__ import annotations

import logging

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel, QMessageBox, QProgressBar, QScrollArea,
                               QTabWidget, QVBoxLayout, QWidget)

from ezgd.platform import IS_WINDOWS
from ezgd.library import repair_reports, script_repair
from ezgd.library.repairs import passed
from ezgd.ui import theme
from ezgd.ui.dialogs.misc import open_folder
from ezgd.ui.icons import icon
from ezgd.ui.widgets.common import button, card, chip, clear_layout, label
from ezgd.ui.widgets.super_deep import CONFIRM as SUPER_DEEP_CONFIRM, BrainPanel, SuperDeepPage

log = logging.getLogger(__name__)


def _describe_change(g: dict) -> str:
    """The exact change a generated fix makes, for the user to see."""
    parts = []
    if g.get("env"):
        parts.append("launch options: " + " ".join(f"{k}={v}" for k, v in g["env"].items()) + " %command%")
    if g.get("args"):
        parts.append(f"game arguments: {g['args']}")
    if g.get("dll_overrides"):
        parts.append("DLL overrides: " + ";".join(f"{k}={v}" for k, v in g["dll_overrides"].items()))
    if g.get("options"):
        parts.append("Proton options: " + ", ".join(g["options"]))
    files: dict[str, list[str]] = {}
    for e in g.get("edits") or []:
        if e.get("kind") == "move_aside":
            parts.append(f"move {e['path']} aside (kept as a backup)")
        else:
            sec = f"[{e['section']}] " if e.get("section") else ""
            files.setdefault(e["path"], []).append(f"{sec}{e.get('key')}={e.get('value')}")
    for path, changes in files.items():                # one entry per file (Unreal fixes set several keys)
        parts.append(f"edit {path}: {', '.join(changes)} (backup kept)")
    return " · ".join(parts)


def _strength(conf: float) -> tuple[str, str]:
    if conf >= 0.8:
        return "Strong evidence", theme.CURRENT.danger
    if conf >= 0.6:
        return "Likely", theme.CURRENT.warning
    return "Possible", theme.CURRENT.muted


class DiagnoseDialog(QDialog):
    def __init__(self, actions, entry, parent=None):
        super().__init__(parent)
        self.actions = actions
        self.bridge = actions.bridge
        self.core = actions.core
        self._applied: set = set()                 # fixes applied in this window (shown as done)
        self.entry = entry
        self._waiting_run = False
        self._findings: list[dict] = []
        self._generated: list[dict] = []
        self._generated_deep: list[dict] = []
        self._diagnosis = {}
        self._runs = []
        self._symptom = ""
        self._trial_rows: dict[int, object] = {}
        self.verdict_text = ""
        self.setWindowTitle(f"Debugging assistant — {entry.title}")
        self.resize(860, 760)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 18, 20, 14)
        outer.addWidget(label(f"Why isn't {entry.title} working?", "h2", wrap=True))
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs)
        diagnose = QWidget()
        self.tabs.addTab(diagnose, "Diagnose")
        self.brain_panel = BrainPanel(self.bridge, self._run_super) if script_repair.SUPER_DEEP_READY and not IS_WINDOWS else None
        self.super_page = None if IS_WINDOWS else SuperDeepPage(lambda: self.tabs.setCurrentIndex(0),
                                        actions.settings.get("reduce_motion", False), self.brain_panel, self._stop_trials)
        if IS_WINDOWS:
            self.tabs.setTabText(0, "Windows Diagnose")
        elif self.brain_panel:
            self.tabs.addTab(self.super_page, "Super Deep")
        else:
            self.tabs.addTab(self.super_page, icon("lock", theme.CURRENT.muted), "Super Deep")
            self.tabs.setTabToolTip(1, "Locked · Work in progress")
        lay = QVBoxLayout(diagnose)
        lay.setContentsMargins(0, 10, 0, 0)
        lay.setSpacing(10)
        srow = QHBoxLayout()
        srow.addWidget(label("What happens?", "muted"))
        self.symptom = QComboBox()
        self.symptom.addItem("Not sure / let the assistant check", "")
        from ezgd.library.fixgen import SYMPTOMS
        for key, text in SYMPTOMS.items():
            self.symptom.addItem(text, key)
        self.symptom.setToolTip("What you see shapes the fixes the assistant builds (a black screen needs different "
                                "fixes than a crash)")
        self.symptom.currentIndexChanged.connect(self._symptom_changed)
        srow.addWidget(self.symptom)
        self.mode = QComboBox()
        self.mode.setAccessibleName("Diagnosis depth")
        for key in ("quick", "standard", "deep"):
            self.mode.addItem(key.title(), key)
        self.mode.setCurrentIndex(1)
        self.mode.setToolTip("Quick · up to four short tests. Standard · follow the evidence. "
                             "Deep · include additional setups and Proton versions from the first search.")
        srow.addWidget(self.mode)
        srow.addStretch(1)
        self.fix_btn = button("Fix my game", "wrench", "primary", on_click=self._fix_my_game,
                              tooltip="Checks everything (and starts the game once to look, when the logs are not "
                                      "clear), repairs what the evidence points to, tests the game and keeps the "
                                      "setup that works — then tells you plainly what happened")
        self.fix_btn.setMinimumHeight(40)
        srow.addWidget(self.fix_btn)
        lay.addLayout(srow)
        self.stats = label("", "small")
        lay.addWidget(self.stats)
        self.summary = label("Reading the game's last run…", "muted", wrap=True, selectable=True)
        lay.addWidget(self.summary)
        from PySide6.QtWidgets import QProgressBar
        self.busy = QProgressBar()                 # "working…" while the logs, files and Steam are checked
        self.busy.setRange(0, 0)
        self.busy.setFixedHeight(4)
        self.busy.setTextVisible(False)
        lay.addWidget(self.busy)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        self.body = QVBoxLayout(body)
        self.body.setSpacing(10)
        scroll.setWidget(body)
        lay.addWidget(scroll, 1)
        self.facts = label("", "small", wrap=True)          # (kept for callers; the facts are tags now)
        self.facts.hide()
        from ezgd.ui.widgets.common import FlowLayout
        self.fact_tags = FlowLayout(spacing=6)
        lay.addLayout(self.fact_tags)
        row = QHBoxLayout()
        # "Fix my game" investigates by itself when the evidence is weak; looking without changing anything is in
        # "More" (the two buttons looked like the same thing — 2026-10-13)
        self.inv_btn = button("Investigate only", "bug", on_click=self._investigate)
        self.inv_btn.hide()
        self.diag_btn = button("Run a diagnostic launch", "bug", on_click=self._diagnostic_run)   # (in "More")
        self.try_btn = button("Try fixes for me", "wrench", on_click=lambda: self._try_fixes(),
                              tooltip="Launches the game a few times, each with a different candidate fix, in a "
                                      "throw-away copy of its prefix — and shows which ones kept it running")
        row.addWidget(self.try_btn)
        self.deep_btn = button("Try everything (slower)", "wrench", on_click=self._try_everything)   # (in "More")
        self.stop_btn = button("Stop", "close", "ghost", on_click=self._stop_trials)
        self.stop_btn.hide()
        row.addWidget(self.stop_btn)
        row.addWidget(button("Check again", "refresh", "ghost", on_click=self.refresh))
        # the less common tools in one menu, so the main choices stand out
        from PySide6.QtWidgets import QMenu
        self.more_btn = button("More", "more", "ghost")
        menu = QMenu(self.more_btn)
        if not IS_WINDOWS:
            menu.addAction("Investigate only — start it once and look (changes nothing)", self._investigate)
            menu.addAction("Try everything (slower, up to 18 setups)", self._try_everything)
            menu.addAction("Run a diagnostic launch (you play, it records)", self._diagnostic_run)
            menu.addSeparator()
        menu.addAction("Open log folder", lambda: open_folder(self.core.paths.logs))
        if IS_WINDOWS:
            self.try_btn.hide()
            self.mode.hide()
            self.fix_btn.setToolTip("Repair missing files and invalid launch settings. Review runtime help below.")
        self.more_btn.setMenu(menu)
        row.addWidget(self.more_btn)
        self.report_btn = button("Share report", "external", "ghost", on_click=self._share)
        row.addWidget(self.report_btn)
        row.addStretch(1)
        row.addWidget(button("Close", variant="ghost", on_click=self.accept))
        lay.addLayout(row)
        self.bridge.event.connect(self._on_event)
        self._fm_rows: dict[str, object] = {}
        self._verdict: dict | None = None
        self._show_stats(self.core.fixing.fix_stats())
        self.refresh()

    def _share(self):
        from PySide6.QtWidgets import QApplication, QPlainTextEdit
        from ezgd.ui.dialogs.controllers import download_folder

        dialog = QDialog(self)
        dialog.setWindowTitle("Share a game diagnosis")
        dialog.resize(650, 460)
        layout = QVBoxLayout(dialog)
        layout.addWidget(label("Review the text below. Nothing is uploaded. Game names, paths, launch arguments "
                               "and raw logs are excluded.", wrap=True))
        report = QPlainTextEdit()
        report.setReadOnly(True)
        layout.addWidget(report, 1)
        text = (self._verdict or {}).get("share") or repair_reports.share_text(
            self._diagnosis, self._verdict, self._runs)
        report.setPlainText(text)
        recent = self._diagnosis.get("history", {}).get("recent", [])
        if not self._verdict and recent and recent[-1].get("report"):
            source = QComboBox()
            source.addItems(["Current diagnosis", "Last repair attempt"])
            source.currentIndexChanged.connect(
                lambda i: report.setPlainText(recent[-1]["report"] if i else text))
            layout.insertWidget(1, source)
        note = label("", wrap=True, selectable=True)
        note.setTextFormat(Qt.PlainText)
        layout.addWidget(note)
        row = QHBoxLayout()
        layout.addLayout(row)

        def copy():
            QApplication.clipboard().setText(report.toPlainText())
            note.setText("Copied. Paste into your message and describe what happened in the game.")

        def save():
            try:
                saved = repair_reports.save(download_folder(), report.toPlainText())
            except OSError as exc:
                note.setText(f"Could not save the report. Try Copy report. {exc}")
                return
            note.setText(f"Attach this file to your message\n{saved}")
            show_file.show()

        row.addWidget(button("Copy report", on_click=copy))
        row.addWidget(button("Save report", variant="primary", on_click=save))
        show_file = button("Show in folder", on_click=lambda: open_folder(download_folder()))
        row.addWidget(show_file)
        show_file.hide()
        row.addStretch()
        row.addWidget(button("Close", on_click=dialog.accept))
        dialog.exec()

    def _history(self, data):
        recent = data.get("recent") or []
        if recent:
            content = QWidget()
            layout = QVBoxLayout(content)
            layout.addWidget(label(repair_reports.history_text(recent), wrap=True, selectable=True))
            stats = data.get("benchmark") or {}
            recovery = stats.get("after_deep") or {}
            if recovery.get("cases"):
                layout.addWidget(label(
                    f"After Deep failed, players confirmed that Super Deep fixed {recovery['confirmed']} of "
                    f"{recovery['cases']} cases on this PC ({recovery['rate']:g}%). "
                    f"{recovery['failed']} unresolved · {recovery['pending']} unconfirmed.",
                    wrap=True))
            if stats.get("api_cases"):
                layout.addWidget(label(f"Windows API failures across the library · {stats['api_confirmed']} of "
                                       f"{stats['api_cases']} repairs confirmed by players.", wrap=True))
            latest = recent[-1]
            if (latest["status"] in ("fixed", "changed", "trying") or latest.get("verify_play")) and "player" not in latest:
                prompt = {"controller": "Did the game respond to your controller during play?",
                          "online": "Could you join and play a multiplayer session?"}
                layout.addWidget(label(prompt.get(latest.get("symptom"),
                                       "After playing, did the last repair solve the original problem?"), wrap=True))
                row = QHBoxLayout()
                layout.addLayout(row)

                def answer(worked):
                    def done(stats):
                        self._show_stats(stats)
                        self.refresh()
                    self.bridge.call(self.core.fixing.record_outcome(self.entry.id, worked, attempt=latest["id"]),
                                     done, lambda err: self.actions.fail("Could not save feedback", err), owner=self)

                row.addWidget(button("Yes, it works", on_click=lambda: answer(True)))
                row.addWidget(button("Still broken", on_click=lambda: answer(False)))
                row.addStretch()
            if data.get("undo"):
                def undo_saved():
                    self.bridge.call(self.core.fixing.undo_last_repair(self.entry.id),
                                     lambda msg: (self.actions.toasts.show("Undo", msg), self.refresh()),
                                     lambda err: self.actions.fail("Could not restore settings", err), owner=self)
                layout.addWidget(button("Undo last settings change", on_click=undo_saved))
            self.body.addWidget(self._section("Repair history · " + self.entry.title, content,
                                              expanded="player" not in latest and (latest["status"] in ("fixed", "trying") or latest.get("verify_play", False))))
        if data.get("mod_undo"):
            self.body.addWidget(button("Restore disabled add-ons", on_click=lambda: self._change_mods()))
        if data.get("script_undo"):
            def undo_scripts():
                def done(msg):
                    self._applied = {key for key in self._applied if key[0] != "script_patch"}
                    self.actions.toasts.show("Undo", msg)
                    self.refresh()
                self.bridge.call(self.core.fixing.undo_script_repair(self.entry.id), done,
                                 lambda err: self.actions.fail("Could not restore scripts", err), owner=self)
            self.body.addWidget(button("Undo last script repair", on_click=undo_scripts))
        measured = data.get("benchmark")
        if measured and measured["cases"]:
            self.body.addWidget(self._section("Super Deep results on this PC", label(
                f"{measured['confirmed']}/{measured['cases']} confirmed repairs ({measured['rate']}%) · "
                f"{measured['startup']} passed startup · {measured['gameplay']} passed gameplay · "
                f"{measured['failed']} unresolved · {measured['unanswered']} awaiting confirmation. "
                "Counts the latest check per game version, problem and hardware setup.", wrap=True)))
        if data.get("statistics"):
            text = ("Across games on this PC. Unanswered attempts count only in the overall total. Stopped and incomplete checks "
                    "are excluded.\n\n" + "\n\n".join(data["statistics"]))
            self.body.addWidget(self._section("Repair results by problem", label(text, wrap=True, selectable=True)))

    # ----------------------------------------------------------------- data
    def refresh(self) -> None:
        self.summary.setText("Checking the game files, launch settings and latest logs…")
        self.busy.show()
        self.bridge.call(self.core.fixing.diagnose_game(self.entry.id, self._symptom), self._show,
                         lambda e: (self.busy.hide(), self.summary.setText(f"Could not analyse the game: {e}")),
                         owner=self)

    # ---------------------------------------------------------- fix my game
    def _show_stats(self, st: dict) -> None:
        self.stats.setText(f"Recorded successes including automatic checks · {st['fixed']} of {st['games']} ({st['rate']}%)"
                           if st.get("games") else "")

    def _run_super(self):
        if self.fix_btn.isEnabled():
            self._fix_my_game(super_deep=True)

    def _fix_my_game(self, confirm: bool = True, *, menu_choice="", super_deep=False) -> None:
        advanced = super_deep or bool(menu_choice)
        if IS_WINDOWS and confirm:
            if QMessageBox.question(self, "Repair on Windows?",
                                    "Restore missing or damaged files from the original archive, recover a missing "
                                    "launch target and reset invalid launch options? File recovery is permanent. "
                                    "You choose whether to install any required Microsoft runtimes.") != QMessageBox.Yes:
                return
        elif confirm and advanced:
            if QMessageBox.question(self, f"Run Super Deep for {self.entry.title}?",
                                    SUPER_DEEP_CONFIRM + "\n\nStart testing?") != QMessageBox.Yes:
                return
        elif confirm and QMessageBox.question(
                self, "Fix my game",
                f"The assistant will check {self.entry.title}, repair what the evidence clearly points to (damaged "
                "files, Steam setup, fix archives, missing runtimes) and then start the "
                "game a few times in a throw-away copy of its prefix to find a setup that works. Game windows will "
                "open and close. Testing stops at a recognized menu. Diagnose checks 20 minutes of gameplay on your "
                "next launch. If gameplay isn’t detected, choose ‘I’m in gameplay’ in Diagnose. "
                "An immediate crash after a successful test can automatically undo the latest settings repair. "
                "Undo restores launch settings and unchanged small config files, including after a restart. "
                "File recovery and runtime installations remain. Start?") != QMessageBox.Yes:
            return
        clear_layout(self.body)
        self._fm_rows.clear()
        c, self._fm_box = card(margins=(16, 12, 16, 12), spacing=6)
        self._fm_head = label("Fixing…", "h2")
        self._fm_box.addWidget(self._fm_head)
        self._fm_bar = QProgressBar()                 # how far it is (the steps report it)
        self._fm_bar.setRange(0, 100)
        self._fm_bar.setValue(0)
        self._fm_box.addWidget(self._fm_bar)
        self.body.addWidget(c)
        self._trial_rows.clear()
        c2, self._trial_box = card(margins=(16, 12, 16, 12), spacing=6)
        self._trial_head = label("Tests", "h2")
        self._trial_box.addWidget(self._trial_head)
        self._trial_card = c2
        self.body.addWidget(c2)
        self.body.addStretch(1)
        for b in (self.mode, self.symptom, self.fix_btn, self.try_btn, self.deep_btn, self.diag_btn, self.more_btn, self.inv_btn):
            b.setEnabled(False)
        self._show_stop(advanced)
        self.summary.setText("Working on it — this takes a few minutes.")
        if self.brain_panel:
            self.brain_panel.set_testing(advanced)
            self.super_page.set_testing(advanced)
        mode = "super_deep" if advanced else self.mode.currentData()
        options = {} if mode == "standard" else {"mode": mode}
        if menu_choice:
            options["menu_choice"] = menu_choice
        self.bridge.call(self.core.fixing.fix_my_game(self.entry.id, self._symptom, **options), self._fix_done,
                         self._fix_failed, owner=self)

    def _fix_failed(self, error):
        self._trials_finished()
        self.tabs.setCurrentIndex(0)
        self.summary.setText(f"Could not finish: {error}")

    def _fm_event(self, p: dict) -> None:
        bar = getattr(self, "_fm_bar", None)
        if bar is not None and p.get("progress") is not None:
            bar.setValue(max(bar.value(), int(round(float(p["progress"]) * 100))))
        if self.brain_panel and self.brain_panel.testing and self.stop_btn.isEnabled():
            self.super_page.update_test(p, bar.value())
        row = self._fm_rows.get(p["step"])
        if row is None:
            row = label("", wrap=True)
            self._fm_rows[p["step"]] = row
            self._fm_box.addWidget(row)
        mark = "…" if p["status"] == "running" else "✓"
        row.setText(f"{mark} {p['step']}" + (f" — {p['detail']}" if p["detail"] else ""))

    def _fix_done(self, v: dict) -> None:
        try:
            if getattr(self, "_fm_bar", None) is not None:
                self._fm_bar.setValue(100)
        except RuntimeError:                          # (the view was rebuilt meanwhile)
            pass
        was_super = self.brain_panel and self.brain_panel.testing
        self._trials_finished()
        if was_super:
            self.super_page.show_result(v)
            self.tabs.setCurrentIndex(0)  # Keep feedback, review and undo actions in view.
        self._fm_head.setText("What the assistant did")
        if not self._trial_rows:
            self._trial_card.hide()
        self._verdict = v
        c, cl = card(margins=(16, 14, 16, 14), spacing=8)
        if v["status"] == "fixed":
            head = label(f"Appears fixed — {self.entry.title} kept running with: {v['kept']}", "h2", wrap=True)
            head.setStyleSheet(f"color: {theme.CURRENT.success};")
        elif v["status"] == "cancelled":
            head = label("Stopped. Completed changes are listed below.", "h2", wrap=True)
        elif v["status"] == "trying":
            head = label(f"On trial: {v['kept']}", "h2", wrap=True)
            cl.addWidget(head)
            head = label(v.get("reason", ""), wrap=True, selectable=True)
        elif v["status"] in ("changed",):
            head = label("Repairs applied — start the game to see if it works now", "h2", wrap=True)
        elif v["status"] == "seen":                   # the test run showed the problem's cause: no game fix for it
            head = label(f"What the test showed: {v.get('reason', '')}", "h2", wrap=True)
        else:
            head = label(f"✗ Not fixed: {v.get('reason', '')}", "h2", wrap=True)
            head.setStyleSheet(f"color: {theme.CURRENT.danger};")
        cl.addWidget(head)
        if IS_WINDOWS and v["status"] == "changed" and v.get("reason"):
            cl.addWidget(label(v["reason"], wrap=True))
        if IS_WINDOWS:
            for finding in self._findings:
                fix = finding.get("fix") or {}
                if fix.get("kind") == "windows_support":
                    cl.addWidget(button(finding["title"] + " · Open Microsoft", "external", "ghost",
                                        on_click=lambda fx=fix: self._apply(fx)))
        if v.get("confidence"):
            cl.addWidget(label(v["confidence"], wrap=True))
        if v.get("failures"):
            cl.addWidget(label("Unsuccessful repairs\n" + "\n".join(v["failures"]), wrap=True, selectable=True))
        if v.get("runs") or v.get("steps"):
            detail = [repair_reports.describe(run) for run in v.get("runs", [])]
            detail.extend(v.get("steps", []))
            cl.addWidget(self._section("Attempts and reasons", label("\n\n".join(detail), wrap=True, selectable=True)))
        if v["applied"]:
            cl.addWidget(label("What was changed:\n" + "\n".join(f"• {a}" for a in v["applied"]), wrap=True,
                               selectable=True))
        if v.get("investigation"):
            cl.addWidget(label("What the investigation found: " + v["investigation"][-1][:600], wrap=True,
                               selectable=True))
        if v.get("report"):
            from pathlib import Path
            rep = Path(v["report"])
            row = QHBoxLayout()
            row.addWidget(label(f"Local investigation log · {rep.name}", "small", wrap=True), 1)
            row.addWidget(button("Open the report", "folder", on_click=lambda: _open_file(rep)))
            cl.addLayout(row)
        if v.get("offer_ge"):
            from ezgd.core.fsutil import format_bytes
            ge = v["offer_ge"]
            cl.addWidget(label(f"A newer Proton build, {ge['tag']}, has not been tried yet — a different Proton is the "
                               "most common fix.", wrap=True))
            self.ge_btn = button(f"Install {ge['tag']} ({format_bytes(ge['size'])}) and try again", "download",
                                 "primary", on_click=lambda: self._install_ge(ge["tag"]))
            cl.addWidget(self.ge_btn)
        if v["status"] == "fixed":
            cl.addWidget(label(f"The test observed {v['checked']}. Play it — did it actually work?"
                               if v.get("checked") else
                               "“Kept running” means it did not crash. Play it — did it actually work?", "small",
                               wrap=True))
            row = QHBoxLayout()
            row.addWidget(button("Yes, it works", "check", "primary", on_click=lambda: self._answer(True)))
            row.addWidget(button("No — undo and show other options", "close",
                                 on_click=lambda: self._answer(False)))
            row.addStretch(1)
            cl.addLayout(row)
        elif v.get("applied") and v.get("before") and v["status"] != "trying":
            def undo():
                self.bridge.call(self.core.fixing.undo_fix_my_game(self.entry.id, v["before"]),
                                 lambda msg: (self.actions.toasts.show("Undo", msg), self.refresh()),
                                 lambda err: self.actions.fail("Could not undo these changes", err), owner=self)
            cl.addWidget(button("Undo settings changes", on_click=undo))
        analysis = v.get("analysis") or {}
        primary = analysis.get("primary_failure")
        if primary and primary[0] == "loader":
            code = " · error " + primary[2] if primary[2] else ""
            cl.addWidget(label("Initial load failure · " + primary[1] + code, "small", wrap=True))
        for idea in analysis.get("hypotheses", [])[:3]:
            cl.addWidget(label(idea, "small", wrap=True))
        if analysis.get("branches"):
            count = len(analysis["branches"])
            cl.addWidget(label(f"New leads explored · {count}", "small", wrap=True))
        if analysis.get("reviews"):
            review = analysis["reviews"][-1]
            cl.addWidget(label(f"Review before finishing · {review['pending']} remaining options considered",
                               "small", wrap=True))
        for trial in analysis.get("comparisons", [])[-8:]:
            parts = [f"Test {trial['trial']} · {trial['runner']}", trial.get("outcome") or "unknown"]
            if trial.get("threads"):
                parts.append(trial["threads"])
            for fault in trial.get("faults", [])[:2]:
                offset = "+" + fault["offset"] if fault.get("offset") else ""
                parts.append(f"{fault['module']}{offset} · {fault['code']} · thread {fault['thread']}")
            cl.addWidget(label(" · ".join(parts), "small", wrap=True))
        for name, row in analysis.get("providers", {}).items():
            cl.addWidget(label(f"{name} · {len(row['exported'])} exports found, {len(row['absent'])} missing, "
                               f"{len(row['unknown'])} unknown. Launch tests verify support.", "small", wrap=True))
        for slot in analysis.get("save_copies", []) if v.get("attempt") else []:
            cl.addWidget(button("Recover a separate copy · " + slot["label"],
                                on_click=lambda key=slot["key"]: self._recover_save(v["attempt"], key)))
        if analysis.get("handoff"):
            cl.addWidget(label("Launcher opened " + ", ".join(analysis["handoff"]), "small", wrap=True))
        if analysis.get("skipped"):
            skipped = list(analysis["skipped"].values())
            cl.addWidget(label(f"Unavailable or incompatible tests ({len(skipped)}) · " + ", ".join(skipped[:5]),
                               "small", wrap=True))
        for note in analysis.get("notes", [])[:12]:
            cl.addWidget(label(note, "small", wrap=True))
        for item in v.get("menu_choices", []):
            cl.addWidget(button("Retest and keep · " + item["label"],
                                on_click=lambda key=item["key"]: self._fix_my_game(menu_choice=key)))
        if v.get("steam_verify"):
            cl.addWidget(button("Verify through Steam", on_click=lambda: self.actions.launch(
                self, self.entry, require_steam=True)))
        if v.get("attempt") and (v.get("analysis") or {}).get("conflict"):
            cl.addWidget(button("Disable the conflicting add-ons", on_click=lambda: self._change_mods(v["attempt"])))
        self.body.insertWidget(0, c)
        self.summary.setText({"cancelled": "Stopped.", "seen": "Check complete.", "trying": "Awaiting gameplay.",
                              "fixed": "Done.", "changed": "Repairs applied.",
                              "nothing": "Nothing to repair automatically."}.get(v["status"], "Done — not fixed."))

    def _recover_save(self, attempt, key):
        self.bridge.call(self.core.fixing.export_save_candidate(self.entry.id, attempt, key),
                         lambda dest: _open_file(dest.parent),
                         lambda err: self.actions.fail("Could not recover a save copy", err), owner=self)

    def _change_mods(self, attempt=None):
        self.bridge.call(self.core.fixing.change_verified_mods(self.entry.id, attempt),
                         lambda msg: (self.actions.toasts.show("Add-ons", msg), self.refresh()),
                         lambda err: self.actions.fail("Could not change add-ons", err), owner=self)

    def _install_ge(self, tag: str) -> None:
        self.ge_btn.setEnabled(False)
        self.ge_btn.setText(f"Downloading {tag}…")
        self.bridge.call(self.core.install_ge_proton(),
                         lambda name: (self.actions.toasts.show(f"{name} installed", "Trying again with it…", "success"),
                                       self._fix_my_game(confirm=False)),
                         lambda e: (self.ge_btn.setEnabled(True), self.ge_btn.setText("Try the install again"),
                                    self.actions.fail("Could not install GE-Proton", e)), owner=self)

    def _answer(self, worked: bool) -> None:
        v = self._verdict or {}

        def done(st: dict) -> None:
            self._show_stats(st)
            if worked:
                self.actions.toasts.show("Great — noted", "The assistant remembers what fixed it.", "success")
            else:
                self.bridge.call(self.core.fixing.undo_fix_my_game(self.entry.id, v.get("before", {})),
                                 lambda msg: (self.actions.toasts.show("Undone", msg), self.refresh()), owner=self)
        self.bridge.call(self.core.fixing.record_outcome(self.entry.id, worked, v.get("applied", []), v.get("attempt")), done, owner=self)

    def _symptom_changed(self, _i: int) -> None:
        self._symptom = self.symptom.currentData() or ""
        if self.brain_panel:
            self.super_page.symptom = self.symptom.currentText() if self._symptom else "Automatic diagnosis"
            self.super_page.set_testing(False)
        self.refresh()

    def _show(self, d: dict) -> None:
        self.busy.hide()
        if self.brain_panel:
            if self.brain_panel.testing:
                return
            self.super_page.set_testing(False)
        # Code changes belong to the isolated Super Deep workflow.
        self._scripts = [f for f in d["findings"] if (f.get("fix") or {}).get("kind") == "script_patch"]
        if self.brain_panel:
            reviews = self.super_page.script_reviews
            clear_layout(reviews)
            for item in self._scripts:
                review = button("Review script repair")
                review.clicked.connect(lambda checked=False, fix=item["fix"], btn=review: self._apply(fix, btn))
                reviews.addWidget(review)
        d = dict(d, findings=[f for f in d["findings"] if f not in self._scripts])
        self._diagnosis = d
        self._verdict = None
        self._runs = []
        self._findings = d["findings"]
        self._generated = d.get("generated") or []
        self._generated_deep = d.get("generated_deep") or []
        clear_layout(self.body)
        steps = {st["kind"]: st["text"] for st in d.get("reasoning") or []}
        self.verdict_text = d["summary"]                        # the whole verdict (tooltip; tests)
        self.summary.setText(steps.get("what") or d["summary"].split(". ")[0] + ".")
        self.summary.setToolTip(d["summary"])
        self._set_facts(d["facts"])
        if d.get("watching"):
            def mark():
                self.bridge.call(self.core.play.mark_gameplay(self.entry.id), self.summary.setText,
                                 lambda err: self.actions.fail("Play check", err), owner=self)
            self.body.addWidget(button("I’m in gameplay · start 20-minute check", on_click=mark))
        if d.get("controller"):
            self.body.addWidget(label("\n".join(d["controller"]), wrap=True, selectable=True))
        if any(f["key"].startswith("rule-error:") for f in self._findings):
            self.body.addWidget(label("Incomplete diagnosis. Some checks failed. See the details in the report.",
                                      wrap=True))
        causes = [f for f in d["findings"] if not f["key"].startswith(("exit:", "rule-error"))]
        top = causes[0] if causes and causes[0]["confidence"] >= 0.5 else None
        self.body.addWidget(self._answer_card(d, top))
        self._history(d.get("history") or {})
        if d.get("reasoning"):
            self.body.addWidget(self._section("Why the assistant thinks so", self._reasoning(d["reasoning"]),
                                              expanded=False))
        others = [f for f in causes if f is not top]
        if others:
            box = QWidget()
            bl = QVBoxLayout(box)
            bl.setContentsMargins(0, 0, 0, 0)
            bl.setSpacing(6)
            for f in others:
                bl.addWidget(self._finding(f, top=False))
            self.body.addWidget(self._section(f"Other possible causes ({len(others)})", box,
                                              expanded=top is None and len(others) <= 3))
        if self._generated:
            self.body.addWidget(self._section(f"Fixes the assistant built for this game ({len(self._generated)})",
                                              self._generated_list(self._generated), expanded=False,
                                              action=("Test them", self._try_fixes)))
        self.body.addStretch(1)

    def _set_facts(self, facts: list[str]) -> None:
        while self.fact_tags.count():
            w = self.fact_tags.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        for fact in facts[:8]:
            t = chip(fact if len(fact) <= 60 else fact[:57] + "…", theme.CURRENT.muted)
            t.setToolTip(fact)
            self.fact_tags.addWidget(t)

    def _answer_card(self, d: dict, top: dict | None) -> QWidget:
        """The answer, big: the cause, how sure, and the one button that fixes it."""
        from PySide6.QtWidgets import QProgressBar
        c, cl = card(margins=(22, 18, 22, 18), spacing=10)
        c.setStyleSheet(f"#card {{ border: 1px solid {theme.CURRENT.accent}; }}")
        head = QHBoxLayout()
        head.setSpacing(14)
        ic = QLabel()
        if top is None:
            name, color = ("info", theme.CURRENT.muted)
        elif not top["fixable"]:
            name, color = ("warning", theme.CURRENT.danger)
        else:
            name, color = ("bug", theme.CURRENT.warning)
        ic.setPixmap(icon(name, color, 34).pixmap(34, 34))
        head.addWidget(ic, 0, Qt.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(6)
        if top is not None:
            title = top["title"]
            first = top["explanation"].split(". ")[0].rstrip(".") + "."
        elif IS_WINDOWS:
            title = "Windows game check"
            first = d["summary"]
        elif not d["run"].get("started"):
            title = "The game has not been started from the app yet"
            first = "Press Play once — or “Fix my game” (top right), which starts it in a test copy and looks."
        elif not d["findings"]:
            title = "No known problem in the logs"
            first = ("The last run looks normal." if not d["suggest_diagnostic_run"] else
                     "If something is wrong anyway, “Fix my game” (top right) starts it once with detailed "
                     "logging to find out more.")
        else:
            title = "No clear cause yet"
            first = "The clues are weak. “Fix my game” (top right) looks closer with one test start and tries the likely fixes."
        h = label(title, None, wrap=True)
        h.setStyleSheet("font-size: 15pt; font-weight: 700;")
        col.addWidget(h)
        col.addWidget(label(first, None, wrap=True))
        if top is not None:
            sure = QHBoxLayout()
            bar = QProgressBar()
            bar.setRange(0, 100)
            bar.setValue(int(round(top["confidence"] * 100)))
            bar.setFixedSize(160, 8)
            bar.setTextVisible(False)
            sure.addWidget(bar)
            sure.addWidget(label(f"Evidence score {int(round(top['confidence'] * 100))}/100", "small"))
            sure.addStretch(1)
            col.addLayout(sure)
        head.addLayout(col, 1)
        cl.addLayout(head)
        row = QHBoxLayout()
        row.addStretch(1)
        if top is not None and top.get("fix"):
            key = (top["fix"]["kind"], top["fix"]["value"])
            b = button(top["fix"]["label"], "wrench", "primary")
            b.setMinimumHeight(40)
            if key in self._applied:
                b.setText("✓ Done")
                b.setEnabled(False)
            b.clicked.connect(lambda _=False, fx=top["fix"], b=b: self._apply(fx, b))
            row.addWidget(b)
        elif top is not None and not top["fixable"]:
            no = label("No setting fixes this under Proton.", "small")
            no.setStyleSheet(f"color: {theme.CURRENT.danger}; font-weight: 600;")
            row.addWidget(no)
        if top is not None:
            det = button("Details", "info", "ghost")
            more = self._details(top)
            more.hide()
            det.clicked.connect(lambda: (more.setVisible(not more.isVisible()),
                                         det.setText("Hide details" if more.isVisible() else "Details")))
            row.insertWidget(0, det)
            cl.addLayout(row)
            cl.addWidget(more)
        else:
            cl.addLayout(row)
        return c

    def _details(self, f: dict) -> QWidget:
        """The full explanation and the log lines behind a finding (shown on request)."""
        w = QWidget()
        wl = QVBoxLayout(w)
        wl.setContentsMargins(0, 4, 0, 0)
        wl.setSpacing(6)
        wl.addWidget(label(f["explanation"], None, wrap=True, selectable=True))
        if f["evidence"]:
            ev = label("\n".join(f["evidence"][:5]), "small", wrap=True, selectable=True)
            ev.setStyleSheet(f"font-family: monospace; color: {theme.CURRENT.muted}; background: {theme.CURRENT.bg3};"
                             " padding: 8px; border-radius: 6px;")
            wl.addWidget(ev)
        return w

    def _section(self, title: str, content: QWidget, expanded: bool = False, action: tuple | None = None) -> QWidget:
        """A folded section: a header to click, the content below it."""
        from PySide6.QtWidgets import QPushButton, QSizePolicy
        c, cl = card(margins=(16, 8, 16, 8), spacing=8)
        head = QHBoxLayout()
        t = QPushButton(("▾  " if expanded else "▸  ") + title)
        t.setCheckable(True)
        t.setChecked(expanded)
        t.setFlat(True)
        t.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        t.setStyleSheet("QPushButton { border: none; background: transparent; text-align: left; padding: 6px 2px; "
                        "font-weight: 650; font-size: 11pt; }")
        t.setCursor(Qt.PointingHandCursor)
        head.addWidget(t, 1)
        if action:
            head.addWidget(button(action[0], "wrench", "ghost", on_click=action[1]))
        cl.addLayout(head)
        content.setVisible(expanded)
        cl.addWidget(content)

        def toggle(on: bool) -> None:
            content.setVisible(on)
            t.setText(("▾  " if on else "▸  ") + title)
        t.toggled.connect(toggle)
        return c

    STEP_TITLES = {"what": "What happened", "last": "Last words", "phase": "How far it got", "history": "History",
                   "agree": "Agrees", "cause": "Conclusion", "ruled_out": "Ruled out", "next": "Next"}
    STEP_ICONS = {"what": "info", "last": "info", "phase": "play", "history": "refresh", "agree": "check",
                  "cause": "bug", "ruled_out": "check", "next": "wrench"}

    def _reasoning(self, steps: list[dict]) -> QWidget:
        """The assistant's reasoning, one step per line — so its conclusion can be checked, not just trusted."""
        w = QWidget()
        wl = QVBoxLayout(w)
        wl.setContentsMargins(0, 0, 0, 0)
        wl.setSpacing(8)
        for st in steps:
            row = QHBoxLayout()
            row.setSpacing(10)
            ic = QLabel()
            ic.setPixmap(icon(self.STEP_ICONS.get(st["kind"], "info"), theme.CURRENT.accent, 16).pixmap(16, 16))
            row.addWidget(ic, 0, Qt.AlignTop)
            text = st["text"]
            for prefix in ("How far it got: ", "Checked and fine: ", "Next step: "):
                text = text.removeprefix(prefix)
            k = label(self.STEP_TITLES.get(st["kind"], ""), "small")
            k.setFixedWidth(96)
            k.setStyleSheet("font-weight: 650;")
            row.addWidget(k, 0, Qt.AlignTop)
            row.addWidget(label(text, None, wrap=True, selectable=True), 1)
            wl.addLayout(row)
        return w

    def _generated_list(self, gen: list[dict]) -> QWidget:
        w = QWidget()
        cl = QVBoxLayout(w)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(6)
        cl.addWidget(label("Made from this game's files, logs and your PC. Nothing is applied until it has been "
                           "tested in a throw-away copy of the prefix.", "small", wrap=True))
        for g in gen:
            t = label(("★ " if g.get("learned_from") else "• ") + g["label"]
                      + (f" — worked for {g['learned_from']} before" if g.get("learned_from") else ""), wrap=True)
            t.setStyleSheet("font-weight: 650;")
            t.setToolTip(g["why"] + ("\n\n" + _describe_change(g) if _describe_change(g) else ""))
            cl.addWidget(t)
            why = label(g["why"], "small", wrap=True)
            why.setContentsMargins(14, 0, 0, 0)
            cl.addWidget(why)
            change = _describe_change(g)
            if change:                                         # the exact change, for those who want to see it
                ch = label(change, "small", wrap=True, selectable=True)
                ch.setStyleSheet(f"font-family: monospace; color: {theme.CURRENT.muted};")
                ch.setContentsMargins(14, 0, 0, 4)
                cl.addWidget(ch)
        return w

    def _generated_card(self, gen: list[dict]) -> QWidget:          # (kept for callers)
        return self._section("Fixes the assistant built for this game", self._generated_list(gen), True,
                             ("Test them", self._try_fixes))

    def _reasoning_card(self, steps: list[dict]) -> QWidget:          # (kept for callers)
        return self._section("Why the assistant thinks so", self._reasoning(steps), True)

    def _finding(self, f: dict, top: bool) -> QWidget:
        """One line per cause: how strong, what, its fix button — the explanation opens on click."""
        c, cl = card(margins=(14, 8, 14, 8), spacing=4)
        head = QHBoxLayout()
        head.setSpacing(10)
        text, color = _strength(f["confidence"])
        dot = QLabel("●")
        dot.setStyleSheet(f"color: {color}; font-size: 12pt;")
        dot.setToolTip(text)
        head.addWidget(dot, 0, Qt.AlignVCenter)
        t = label(f["title"], None, wrap=True)
        t.setStyleSheet("font-weight: 650;")
        head.addWidget(t, 1)
        if f["fix"]:
            key = (f["fix"]["kind"], f["fix"]["value"])
            b = button(f["fix"]["label"], "wrench", None)
            if key in self._applied:
                b.setText("✓ Done")
                b.setEnabled(False)
            b.clicked.connect(lambda _=False, fx=f["fix"], b=b: self._apply(fx, b))
            head.addWidget(b, 0, Qt.AlignVCenter)
        det = button("", "info", "ghost", tooltip="Why, and the log lines behind it")
        head.addWidget(det, 0, Qt.AlignVCenter)
        cl.addLayout(head)
        if f.get("learned"):                    # what the app saw on this computer (ezgd.core.app_core learning)
            ln = label(("✗ " if "did not help" in f["learned"] else "✓ ") + f["learned"], "small", wrap=True)
            ln.setStyleSheet(f"color: {theme.CURRENT.danger if 'did not help' in f['learned'] else theme.CURRENT.success};")
            cl.addWidget(ln)
        more = self._details(f)
        if not f["fix"] and not f["fixable"] and not f["key"].startswith("anticheat:"):
            no = label("No setting fixes this under Proton.", "small")
            no.setStyleSheet(f"color: {theme.CURRENT.danger}; font-weight: 600;")
            more.layout().addWidget(no)
        more.hide()
        det.clicked.connect(lambda: more.setVisible(not more.isVisible()))
        cl.addWidget(more)
        return c

    # -------------------------------------------------------------- actions
    def _apply(self, fix: dict, btn=None) -> None:
        if fix["kind"] == "windows_support":
            from PySide6.QtCore import QUrl
            from PySide6.QtGui import QDesktopServices
            from ezgd.library.windows_diagnose import SUPPORT
            url = SUPPORT.get(fix["value"])
            if url and not QDesktopServices.openUrl(QUrl(url)):
                QMessageBox.information(self, "Microsoft support", url)
            return
        if fix["kind"] == "script_patch":
            if not self.brain_panel or self.brain_panel.testing:
                return
            preview = next((f["explanation"] for f in self._scripts if f.get("fix") == fix), None)
            if not preview or QMessageBox.question(
                    self, "Edit installed script?", preview + "\n\nLaunch the game afterwards to verify. "
                    "You can undo this change in Diagnose. Apply now?", QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No) != QMessageBox.Yes:
                return
        if fix["kind"] == "command":
            from PySide6.QtGui import QGuiApplication
            QGuiApplication.clipboard().setText(fix["value"])
            QMessageBox.information(self, "Command copied", "This needs administrator rights, so the app cannot do "
                                    f"it for you. Paste it into a terminal:\n\n{fix['value']}")
            return
        if fix["kind"] == "system":
            self.actions.navigate.emit("system-check")
            return
        if fix["kind"] == "reset_prefix" and QMessageBox.question(
                self, "Rebuild prefix", "The current prefix is moved aside (kept, not deleted) and a fresh one is "
                "created the next time you press Play. Afterwards the assistant offers to copy your saves into it. "
                "Continue?") != QMessageBox.Yes:
            return
        import shiboken6
        original = btn.text() if btn is not None else ""

        def state(text: str, enabled: bool) -> None:
            if btn is not None and shiboken6.isValid(btn):
                btn.setText(text)
                btn.setEnabled(enabled)
        state("Installing… (this can take a few minutes)" if fix["kind"] == "winetricks" else "Working…", False)

        def ok(msg: str) -> None:
            self._applied.add((fix["kind"], fix["value"]))
            state("✓ Done", False)
            self.actions.toasts.show("Fix applied", msg, "success")
            self.refresh()

        def failed(e: BaseException) -> None:
            state(original or "Try again", True)
            self.actions.fail("Could not apply the fix", e)
        self.bridge.call(self.core.fixing.apply_fix(self.entry.id, fix["kind"], fix["value"]), ok, failed, owner=self)

    # --------------------------------------------------------------- trials
    def _try_everything(self) -> None:
        self._try_fixes(deep=True)

    def _try_fixes(self, deep: bool = False) -> None:
        n = "up to 18" if deep else "several"
        extra = (" It also tries general fixes the findings do not point at (synchronisation, CPU cores, locale, "
                 "renderers, the overlay, the runtime …) and stops at the first setup that keeps the game running. "
                 "This can take 10–15 minutes." if deep else "")
        if QMessageBox.question(
                self, "Try everything" if deep else "Try fixes for me",
                f"The assistant will start {self.entry.title} {n} times (up to a minute each), every time with "
                "a different candidate fix, in a throw-away copy of its prefix — your real prefix and saves are not "
                "touched and nothing is changed until you choose a setup. Game windows will open and close; you can "
                f"press Stop at any time.{extra} Start?") != QMessageBox.Yes:
            return
        clear_layout(self.body)
        self._trial_rows.clear()
        c, self._trial_box = card(margins=(16, 12, 16, 12), spacing=6)
        self._trial_head = label("Trying fixes…", "h2")
        self._trial_box.addWidget(self._trial_head)
        self._trial_box.addWidget(label("“Kept running” means the game did not crash or quit within the test time — "
                                        "check that it actually looked right before keeping a setup.", "small",
                                        wrap=True))
        self.body.addWidget(c)
        self.body.addStretch(1)
        self.try_btn.setEnabled(False)
        self.deep_btn.setEnabled(False)
        self.more_btn.setEnabled(False)
        self.diag_btn.setEnabled(False)
        self._show_stop()
        self.summary.setText("Testing candidate fixes one after another…")
        gen = self._generated + (self._generated_deep if deep else [])
        trials = (self.core.fixing.run_trials(self.entry.id, self._findings, gen, deep=True, symptom=self._symptom) if deep
                  else self.core.fixing.run_trials(self.entry.id, self._findings, gen, symptom=self._symptom))
        self.bridge.call(trials, self._trials_done,
                         lambda e: (self._trials_finished(), self.actions.fail("Could not run the trials", e)),
                         owner=self)

    def _investigate(self) -> None:
        if QMessageBox.question(
                self, "Investigate automatically",
                f"The assistant will start {self.entry.title} once (up to a minute) in a throw-away copy of its "
                "prefix, with Wine's detailed logging, and analyse what happens — which DLLs load, every error and "
                "where it stops. A game window may open and close; your real prefix and saves are not touched. "
                "Start?") != QMessageBox.Yes:
            return
        clear_layout(self.body)
        self._trial_rows.clear()
        c, self._trial_box = card(margins=(16, 12, 16, 12), spacing=6)
        self._trial_head = label("Investigating…", "h2")
        self._trial_box.addWidget(self._trial_head)
        self.body.addWidget(c)
        self.body.addStretch(1)
        for b in (self.fix_btn, self.try_btn, self.deep_btn, self.diag_btn, self.inv_btn, self.more_btn):
            b.setEnabled(False)
        self._show_stop()
        self.summary.setText("Running the game once with detailed logging…")

        def done(d: dict) -> None:
            self._trials_finished()
            self._show(d)
            r = d.get("investigation") or {}
            self.summary.setText("Investigation: " + (r.get("detail") or "") + ". " + d["summary"])
        self.bridge.call(self.core.fixing.investigate(self.entry.id, self._symptom), done,
                         lambda e: (self._trials_finished(), self.actions.fail("Could not investigate", e)),
                         owner=self)

    def _trial_repairs(self, findings: list[dict]) -> None:
        """Causes the test runs revealed whose fix changes the real prefix (not testable in a copy): offered."""
        try:
            c, cl = card(margins=(16, 12, 16, 12), spacing=6)
            cl.addWidget(label("The test runs also found", "h2"))
            cl.addWidget(label("These were found in the detailed logs of the tests. They change the game's real "
                               "prefix, so they were not tried in the copies — apply them, then press Play or "
                               "“Try fixes for me” again.", "small", wrap=True))
            self.body.insertWidget(max(0, self.body.count() - 1), c)
            for f in findings:
                self.body.insertWidget(max(0, self.body.count() - 1), self._finding(f, top=False))
        except RuntimeError:
            pass

    def _stop_trials(self) -> None:
        self.bridge.call(self.core.fixing.cancel_trials())
        self.stop_btn.setEnabled(False)
        if self.brain_panel and self.brain_panel.testing:
            self.super_page.stop.setEnabled(False)
            self.super_page.detail.setText("Stopping the current test…")

    def _trial_event(self, p: dict) -> None:
        from shiboken6 import isValid
        row = self._trial_rows.get(p["index"])
        if row is not None and not isValid(row):           # the results were cleared for a new round of tests
            row = None
        if row is None:
            box = getattr(self, "_trial_box", None)
            if box is None or not isValid(box):
                return
            row = label("", wrap=True)
            self._trial_rows[p["index"]] = row
            self._trial_box.addWidget(row)
        if p["status"] == "running":
            row.setText(f"{p['index']}/{p['total']} · {p['label']} — running…")
        else:
            r = p["result"]
            mark = {"ran": "✓", "crashed": "✗", "exited": "✗", "error": "!", "cancelled": "–",
                    "symptom": "✗"}.get(r["outcome"], "?")
            if r["outcome"] == "ran" and not passed(r):
                mark = "✗"
            row.setText(f"{mark} {p['label']} — {r['detail']}")
            color = theme.CURRENT.success if passed(r) else theme.CURRENT.danger if r["outcome"] in (
                "crashed", "exited", "error") else theme.CURRENT.muted
            row.setStyleSheet(f"color: {color};")

    def _trials_done(self, results: list[dict]) -> None:
        self._runs = results
        self._verdict = None
        from shiboken6 import isValid
        self._trials_finished()
        head = getattr(self, "_trial_head", None)
        if head is not None and isValid(head):            # (the results may have been cleared meanwhile)
            head.setText(f"Results ({len(results)} setup{'s' if len(results) != 1 else ''} tested)")
        good = sorted([r for r in results if passed(r)],          # really in the game first
                      key=lambda r: (bool(r.get("stuck")), -len(r.get("progress") or [])))
        if not results:
            self.summary.setText("No trials were run.")
            return
        if not good:
            self.summary.setText(f"None of the {len(results)} setups kept the game running. The cause is probably "
                                 "something no setting changes (see the findings: “Check again”).")
            return
        baseline_ok = passed(results[0])
        self.summary.setText(
            ("The current setup kept running too, so the problem may be later in the game or in what you see "
             "(black screen, no sound) — tell the assistant what happens with a diagnostic launch."
             if baseline_ok else f"{len(good)} setup(s) kept the game running where the current one did not."))
        for r in good:
            if not r["overrides"]:
                continue
            row = QHBoxLayout()
            row.addWidget(label(f"{r['label']}" + ("  (built by the assistant)" if r.get("generated") else "")
                                + ("  — ⚠ may be stuck at start-up" if r.get("stuck") else ""), None), 1)
            row.addWidget(button("Use this setup", "check", "primary",
                                 on_click=lambda r=r: self._use_setup(r)))
            w = QWidget()
            w.setLayout(row)
            self._trial_box.addWidget(w)

    def _show_stop(self, advanced=False) -> None:
        if not IS_WINDOWS:
            self.tabs.setTabEnabled(1, advanced)  # Only Super Deep has a second Stop control.
        self.stop_btn.setEnabled(True)
        self.stop_btn.show()

    def _trials_finished(self) -> None:
        if self.brain_panel:
            self.brain_panel.set_testing(False)
            self.super_page.set_testing(False)
        if not IS_WINDOWS:
            self.tabs.setTabEnabled(1, True)
        self.mode.setEnabled(True)
        self.symptom.setEnabled(True)
        self.try_btn.setEnabled(True)
        self.deep_btn.setEnabled(True)
        self.more_btn.setEnabled(True)
        self.inv_btn.setEnabled(True)
        self.fix_btn.setEnabled(True)
        self.diag_btn.setEnabled(True)
        self.stop_btn.hide()
        self.stop_btn.setEnabled(True)

    def _use_setup(self, r: dict) -> None:
        problems = [f["key"] for f in self._findings[:3]] + ([f"symptom:{self._symptom}"] if self._symptom else [])
        self.bridge.call(self.core.fixing.apply_trial(self.entry.id, r["overrides"], r.get("gen_id"), problems),
                         lambda msg: self.actions.toasts.show("Setup saved", msg, "success"),
                         lambda e: self.actions.fail("Could not save the setup", e), owner=self)

    def _diagnostic_run(self) -> None:
        if QMessageBox.question(self, "Diagnostic launch", f"Start {self.entry.title} with detailed logging? Use it "
                                "as usual until the problem happens (or close it); the assistant then explains what "
                                "it recorded.") != QMessageBox.Yes:
            return
        self._waiting_run = True
        self.summary.setText("The game is running with detailed logging… close it (or wait until it fails) and the "
                             "analysis appears here.")
        self.bridge.call(self.core.library_call("launch", self.entry.id, True, True), lambda _p: None,
                         lambda e: (setattr(self, "_waiting_run", False),
                                    self.actions.fail("Could not start the diagnostic launch", e)), owner=self)

    def _on_event(self, name: str, payload) -> None:
        try:
            self._handle_event(name, payload)
        except RuntimeError as exc:                        # a part of this window was already rebuilt or closed
            log.debug("diagnose window: event %s after its widget went: %s", name, exc)

    def _handle_event(self, name: str, payload) -> None:
        if name == "trial" and isinstance(payload, dict) and payload.get("id") == self.entry.id:
            self._trial_event(payload)
            return
        if name == "trial_repairs" and isinstance(payload, dict) and payload.get("id") == self.entry.id:
            self._trial_repairs(payload.get("findings") or [])
            return
        if name == "fixmygame" and isinstance(payload, dict) and payload.get("id") == self.entry.id:
            self._fm_event(payload)
            return
        if name == "proton_install" and isinstance(payload, dict) and getattr(self, "ge_btn", None) is not None:
            from ezgd.core.fsutil import format_bytes
            try:
                if payload["status"] == "unpacking":
                    self.ge_btn.setText(f"Unpacking {payload['tag']}…")
                elif payload["status"] != "done" and payload.get("total"):
                    self.ge_btn.setText(f"Downloading {payload['tag']}: {format_bytes(payload['received'])} of "
                                        f"{format_bytes(payload['total'])}")
            except RuntimeError:
                pass
        if name == "game_state" and isinstance(payload, dict) and payload.get("id") == self.entry.id \
                and not payload.get("running") and self._waiting_run:
            self._waiting_run = False
            self.refresh()

    def done(self, r: int) -> None:
        try:
            self.bridge.event.disconnect(self._on_event)
        except (RuntimeError, TypeError):
            pass
        super().done(r)


def _open_file(path) -> None:
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QDesktopServices
    from ezgd.ui.dialogs.misc import _open_host
    if not _open_host(str(path)):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def open_diagnose(actions, entry, parent) -> None:
    DiagnoseDialog(actions, entry, parent).exec()
