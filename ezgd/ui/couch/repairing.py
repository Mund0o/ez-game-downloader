"""Finding out what is wrong with a game and repairing it, with its progress and history."""

from __future__ import annotations

from ezgd.platform import IS_WINDOWS
from ezgd.ui.couch.overlay import Overlay
from ezgd.ui.couch.part import CouchPart


class Repairing(CouchPart):
    def fix_progress(self, payload: dict) -> None:
        """“Fix my game” reports a step: the progress bar and the line above it follow."""
        o = self.w.overlay
        if o is None or o.tag != f"fixing:{payload.get('id')}":
            return
        if payload.get("progress") is not None:
            o.progress = max(o.progress or 0.0, float(payload["progress"]))
        detail = str(payload.get("detail") or "")
        o.text = f"{payload.get('step', '')}" + (f" — {detail}" if detail else "")
        if len(o.text) > 260:
            o.text = o.text[:257] + "…"
        self.w.update()

    def diagnose_list(self, e) -> None:
        """The debugging assistant's findings (the desktop's Diagnose), strongest first, each with its fix."""
        self.w.menus.busy("Looking at the game…", "Its files, setup and logs — a few seconds.")

        def got(d: dict) -> None:
            fs = sorted((f for f in d.get("findings", []) if (f.get("fix") or {}).get("kind") != "script_patch"),
                        key=lambda f: -f.get("confidence", 0))
            if not fs:
                self.w.menus.message("Nothing wrong found", d.get("summary")
                                     or "The files, the setup and the logs look "
                                     "fine. Fix problems can test-start the game.")
                return
            rows = []
            for f in fs[:14]:
                c = f.get("confidence", 0)
                how = "Very likely" if c >= 0.85 else "Likely" if c >= 0.6 else "Possible" if c >= 0.35 else "Unsure"
                fix = f.get("fix")
                note = f"{how} · {fix['label']}" if fix else f"{how} · " + ("no setting fixes this" if not
                                                                            f.get("fixable", True) else "details")
                rows.append((f["title"], lambda f=f: self._finding(e, f), "primary" if fix and c >= 0.6 else "ghost",
                             note))
            rows.append(("Fix problems for me", lambda: (self.w.menus.close(), self.fix_game(e)), "ghost",
                         "Repair game files and launch settings" if IS_WINDOWS else
                         "Repairs what is certain and test-starts the game"))
            rows.append(("Close", self.w.menus.close, "ghost", ""))
            self.w.menus.menu(f"What's wrong with {e.title}", rows, text=d.get("summary") or "")
        self.bridge.call(self.bridge.core.fixing.diagnose_game(e.id), got,
                         lambda err: self.w.menus.message("Could not look at the game", str(err)), owner=self.w)

    def _finding(self, e, f: dict) -> None:
        fix = f.get("fix")
        lines = [("Seen", ev) for ev in (f.get("evidence") or [])[:3]]
        buttons = []
        if fix and fix.get("kind") == "windows_support":
            from PySide6.QtCore import QUrl
            from PySide6.QtGui import QDesktopServices
            from ezgd.library.windows_diagnose import SUPPORT
            if link := SUPPORT.get(fix["value"]):
                buttons.append((fix["label"], lambda: QDesktopServices.openUrl(QUrl(link)), "primary"))
        elif fix and fix.get("kind") != "command":
            def apply() -> None:
                self.w.menus.busy("Applying the fix…", fix["label"])
                self.bridge.call(self.bridge.core.fixing.apply_fix(e.id, fix["kind"], fix["value"]),
                                 lambda msg: (self.w.menus.close(), self.w.toasts.show("Fix applied", str(msg or
                                                                                           fix["label"]), "success")),
                                 lambda err: self.w.menus.message("Could not apply the fix", str(err)), owner=self.w)
            action = "Apply script repair" if fix["kind"] == "script_patch" else fix["label"]
            buttons.append((action, apply, "primary"))
        buttons.append(("Back", lambda: self.diagnose_list(e), "ghost"))
        self.w.menus.show(f["title"], f.get("explanation") or "", buttons, lines=lines)

    def fix_game(self, e) -> None:
        from ezgd.library.fixgen import SYMPTOMS
        rows = [("Automatic diagnosis", lambda: self.choose_mode(e, ""), "primary")]
        rows += [(text, lambda key=key: self.choose_mode(e, key), "ghost") for key, text in SYMPTOMS.items()]
        rows.append(("Repair history and reports", lambda: self._repair_history(e), "ghost"))
        self.w.menus.menu(e.title, rows, "What goes wrong?")

    def choose_mode(self, e, symptom):
        if IS_WINDOWS:
            self._confirm_repair(e, symptom, "standard")
            return
        modes = [("quick", "Up to four short tests"), ("standard", "Follow the evidence"),
                 ("deep", "Include more settings and Proton versions from the first search")]
        rows = [(key.title(), lambda key=key: self._confirm_repair(e, symptom, key), "ghost", note)
                for key, note in modes]

        def preview():
            def back():
                self.choose_mode(e, symptom)
                self.w.overlay.focus = len(modes)
            from ezgd.ui.widgets.super_deep import STEPS, package_label
            self.w.menus.show("Super Deep", "Work in progress", [("Back", back, "primary")],
                              lines=[(title, text) for _, _, title, text in STEPS] + [("The Brain", package_label())],
                              cancel=back, tag="super-deep")

        from ezgd.library import script_repair
        if script_repair.SUPER_DEEP_READY:
            rows.append(("Super Deep", lambda: self._brain_menu(e, symptom), "ghost", "Set up The Brain or run tests"))
        else:
            rows.append(("Super Deep", preview, "ghost", "Locked · Work in progress"))
        rows.append(("Back", lambda: self.fix_game(e), "ghost"))
        self.w.menus.menu("Diagnosis depth", rows, focus=1)

    def _brain_menu(self, e, symptom, action="status"):
        from ezgd.ui.widgets.super_deep import BRAIN_INFO, LOCAL, brain_controls

        def back():
            self.choose_mode(e, symptom)
            self.w.overlay.focus = 3

        def control(key):
            self._brain_menu(e, symptom, key)

        def show(state):
            if self.w.overlay is not pending:
                return
            info, title, key = brain_controls(state)
            rows = []
            if state["installed"] and not state["installing"]:
                rows.append(("Run Super Deep", lambda: self._confirm_repair(e, symptom, "super_deep"), "primary",
                             "Test repairs on a copy, then check gameplay on your next launch."))
            if key:
                rows.append((title, lambda: control(key), "ghost" if rows else "primary"))
            rows.append(("Back", back, "ghost"))
            lines = [] if state["installing"] else [("The Brain", BRAIN_INFO), ("Gameplay", LOCAL)]
            self.w.menus.menu("Super Deep", rows, " ".join([info, state["note"]]).strip(), lines=lines)
            self.w.overlay.cancel = back
            if state["installing"]:
                self.w.overlay.tag = "brain"
                self.w.overlay.refresh_brain = lambda: control("status")
                self.brain_progress(state)

        def fail(err):
            if self.w.overlay is pending:
                self.w.menus.message("The Brain", str(err))

        installing = action == "install"
        self.w.menus.show("The Brain", "Preparing…",
                          [("Pause installation", lambda: control("off"), "ghost")] if installing else
                          [("Back", back, "ghost")], cancel=back, tag="brain" if installing else "")
        pending = self.w.overlay
        self.bridge.call(self.bridge.core.brain_control(action), show, fail, owner=self.w)

    def brain_progress(self, state):
        o = self.w.overlay
        if o is None:
            return
        if o.tag == "brain" and state["installing"]:
            from ezgd.ui.widgets.super_deep import INSTALLING, transfer_text
            o.text = f"{INSTALLING}  {transfer_text(state)}"
        elif o.tag == "brain" and o.refresh_brain:
            o.refresh_brain()
        elif o.tag.startswith("fixing:") and not state["enabled"] and len(o.buttons) > 1:
            o.buttons = o.buttons[:1]
            o.focus = 0
            o.text = "The Brain is off. Testing will continue."
        else:
            return
        self.w.update()

    def _repair_history(self, e):
        from ezgd.library import repair_reports
        from ezgd.ui.dialogs.controllers import download_folder

        def show(data):
            recent = data.get("recent", [])
            rows = []
            latest = recent[-1] if recent else {}
            if (latest.get("status") in ("trying", "fixed", "changed")
                or latest.get("verify_play")) and "player" not in latest:
                def feedback(worked):
                    self.bridge.call(self.bridge.core.fixing.record_outcome(e.id, worked, attempt=latest["id"]),
                                     lambda _: self._repair_history(e), fail, owner=self.w)
                rows.extend([("It works in gameplay", lambda: feedback(True), "primary"),
                             ("Still broken", lambda: feedback(False), "ghost")])
            if data.get("script_undo"):
                rows.append(("Undo last script repair", lambda: self.w.menus.show(
                    "Restore original scripts?", "Later edits are preserved.",
                    [("Undo", lambda: self.bridge.call(self.bridge.core.fixing.undo_script_repair(e.id),
                                                       lambda msg: self.w.menus.message("Undo", msg), fail,
                                                       owner=self.w),
                      "primary"), ("Cancel", lambda: show(data), "ghost")]), "ghost"))
            if data.get("undo"):
                rows.append(("Undo last settings change", lambda: self.w.menus.show(
                    "Restore previous settings?", "Later player edits are preserved.",
                    [("Undo", lambda: self.bridge.call(self.bridge.core.fixing.undo_last_repair(e.id),
                                                       lambda msg: self.w.menus.message("Undo", msg), fail,
                                                       owner=self.w),
                      "primary"), ("Cancel", lambda: show(data), "ghost")]), "ghost"))

            def review(item):
                report = item.get("report", "")
                def save():
                    try:
                        path = repair_reports.save(download_folder(), report)
                        self.w.menus.message("Saved report", str(path))
                    except OSError as exc:
                        fail(exc)
                def page(index):
                    lines = report.splitlines()
                    buttons = [("Save report to Downloads", save, "primary")] if report else []
                    if index + 4 < len(lines):
                        buttons.append(("Next page", lambda: page(index + 4), "ghost"))
                    if index:
                        buttons.append(("Previous page", lambda: page(index - 4), "ghost"))
                    buttons.append(("Back", lambda: show(data), "ghost"))
                    self.w.menus.menu("Repair details", buttons, repair_reports.history_text([item])[:240],
                                      lines=[("", line) for line in lines[index:index + 4]])
                page(0)

            for item in reversed(recent):
                title = repair_reports.history_text([item]).splitlines()[0]
                rows.append((title, lambda item=item: review(item), "ghost", item.get("change", "")))
            rows.append(("Back", lambda: self.fix_game(e), "ghost"))
            self.w.menus.menu("Repair history", rows, "Select an attempt to review its report." if recent else
                              "No repairs recorded yet.")

        def fail(err):
            self.w.menus.message("Repair history", str(err))
        self.w.menus.busy("Reading repair history…", e.title)
        self.bridge.call(self.bridge.core.fixing.game_repair_history(e.id), show, fail, owner=self.w)

    def _confirm_repair(self, e, symptom, mode):
        if e.id in self.w.running:
            self.w.menus.message("Quit the game first", "The game has to be closed to check it.")
            return

        def go() -> None:
            stop = lambda: self._stop_fix(e)                                              # noqa: E731
            self.w.overlay = Overlay(f"Fixing {e.title}…", "Looking at the files, the setup and the logs.", busy=True,
                                     tag=f"fixing:{e.id}", progress=0.0, cancel=stop,
                                     buttons=[("■  Stop testing", stop, "ghost")])
            if mode == "super_deep" and self.bridge.core.settings.settings.brain_enabled:
                self.w.overlay.buttons.append(("Turn off The Brain", lambda: self.bridge.call(
                    self.bridge.core.brain_control("off"), owner=self.w), "ghost"))
            self.w.update()
            self.bridge.call(self.bridge.core.fixing.fix_my_game(e.id, symptom, True, mode=mode),
                             lambda v: self._fixed(e, v),
                             lambda err: self.w.menus.message("Could not check the game", str(err)), owner=self.w)
        if mode == "super_deep":
            from ezgd.ui.widgets.super_deep import CONFIRM
            def back():
                self._brain_menu(e, symptom)
            self.w.menus.show(f"Run Super Deep for {e.title}?", CONFIRM,
                              [("Start testing", go, "primary"), ("Cancel", back, "ghost")], cancel=back)
            return
        if IS_WINDOWS:
            self.w.menus.show("Windows Diagnose", "Restore damaged game files from the original archive and "
                              "repair invalid launch settings? Restored files stay in place. Launch afterwards "
                              "to check the result.", [("Fix problems", go, "primary"),
                                                       ("Cancel", self.w.menus.close, "ghost")])
            return
        self.w.menus.show(f"Fix {e.title}?", "The app checks the game and repairs what it is sure about. It may start "
                          "the game for a test. Tests stop at a detected menu. Diagnose checks 20 minutes of gameplay "
                          "on your next launch. Use ‘I’m in gameplay’ in the quick menu if needed. An immediate crash "
                          "can undo the latest repair.", [("Fix problems", go, "primary"),
                                                 ("Cancel", self.w.menus.close, "ghost")])

    def _stop_fix(self, e) -> None:
        """B / "Stop testing" while Fix my game runs: the test start is ended (the game closed) and the answer so far
        comes back — the same as Cancel in the desktop's Diagnose."""
        o = self.w.overlay
        if o is None or o.tag != f"fixing:{e.id}" or not o.buttons:
            return
        o.text = "Stopping the test — the game is closed…"
        o.buttons = []
        self.bridge.call(self.bridge.core.fixing.cancel_trials(), lambda _r: None, lambda _err: None, owner=self.w)
        self.w.update()

    def _fixed(self, e, v: dict) -> None:
        applied = v.get("applied") or []
        lines = [("Failed", a) for a in (v.get("failures") or [])[:3]]
        if v.get("confidence"):
            lines.insert(0, ("Evidence", v["confidence"]))
        lines += [("Changed", a) for a in applied[:6]]
        status = v.get("status")
        if status == "fixed":
            title = f"Appears fixed — {e.title} ran in the test"
            text = f"It kept running with: {v.get('kept') or 'the repaired setup'}. Play it — does it work now?"

            def answer(worked: bool) -> None:
                self.w.menus.close()

                def done(_st) -> None:
                    if worked:
                        self.w.toasts.show("Great — noted", "The assistant remembers what fixed it.", "success")
                    else:
                        self.bridge.call(self.bridge.core.fixing.undo_fix_my_game(e.id, v.get("before", {})),
                                         lambda msg: self.w.toasts.show("Undone", msg), owner=self.w)
                self.bridge.call(self.bridge.core.fixing.record_outcome(e.id, worked, applied, v.get("attempt")),
                                 done, owner=self.w)
            self.w.menus.show(title, text,
                              [("▶  Play now", lambda: (self.w.menus.close(), self.w.playing.play(e)), "play"),
                               ("It works", lambda: answer(True), "primary"),
                               ("Still broken — undo", lambda: answer(False), "ghost")], lines=lines)
            return
        if status in ("changed", "trying"):
            self.w.menus.show("Repairs applied", v.get("reason") or "Start the game to see if it works now.",
                              [("▶  Play now", lambda: (self.w.menus.close(), self.w.playing.play(e)), "play"),
                               ("Repair history", lambda: self._repair_history(e), "ghost"),
                               ("Close", self.w.menus.close, "ghost")], lines=lines)
            return
        reason = v.get("reason") or ("Nothing to repair automatically." if status == "nothing" else "")
        title = {"cancelled": "Stopped", "seen": "Test results"}.get(status, "Not fixed")
        self.w.menus.show(title, reason + " The desktop's Diagnose (Library) shows every finding in detail.",
                          [("Close", self.w.menus.close, "primary")], lines=lines)
