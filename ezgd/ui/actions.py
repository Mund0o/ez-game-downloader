"""User flows shared by several pages (download, launch, report)."""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QFileDialog, QMessageBox, QWidget

from ezgd.sources.base import ManualActionRequired
from ezgd.ui.wishes import Wishes
from ezgd.ui import theme
from ezgd.ui.dialogs.download_options import DownloadOptionsDialog
from ezgd.ui.dialogs.misc import AddDownloadDialog, ConfirmLaunchDialog, ReportDialog, open_folder, open_url

log = logging.getLogger(__name__)


def error_text(err: BaseException) -> str:
    return str(err) or type(err).__name__


class Actions(QObject):
    navigate = Signal(str)            # page key
    download_added = Signal(dict)
    browser_downloads_changed = Signal()   # in-app browser transfers (ezgd.ui.dialogs.browser)

    def __init__(self, bridge, covers, toasts, settings: dict, parent=None):
        super().__init__(parent)
        self.bridge = bridge
        self.core = bridge.core
        self.covers = covers
        self.toasts = toasts
        self.settings = settings
        self.installed_keys: set[str] = set()
        self._told_in_steam: set[int] = set()
        self.wishes = Wishes(self)                  # the hearts on game cards

    # ------------------------------------------------------------ downloads
    def _download_values(self, parent: QWidget, prep: dict, ask: bool) -> dict | None:
        """The folder, files and extraction for a download: the usual ones, without a window, unless the user asked
        for the options or there is something to decide. None: cancelled."""
        dlg = DownloadOptionsDialog(prep, self.settings, parent)
        try:
            if (ask or dlg.must_ask()) and dlg.exec() != DownloadOptionsDialog.Accepted:
                return None
            return dlg.values()
        finally:
            dlg.deleteLater()

    def start_download(self, parent: QWidget, game_id: str, method_index: int, on_done=None,
                       on_manual=None, ask: bool = False, on_stop=None) -> None:
        """``on_manual(reason, url)``: the link turned out to need a browser; true when the caller opened one.
        ``on_stop()``: it ended without a download (cancelled, or an error the user has been told about)."""
        self.toasts.show("Preparing download…", "Fetching the download reference from the source.")
        stop = on_stop or (lambda: None)

        def prepared(prep: dict) -> None:
            v = self._download_values(parent, prep, ask)
            if v is None:
                stop()
                return
            self.bridge.call(self.core.start_prepared(prep["token"], v["dest_dir"], selected_files=v["selected_files"],
                                                      auto_extract=v["auto_extract"], extract_dest=v["extract_dest"]),
                             lambda snap: self._added(snap, on_done, v["dest_dir"]),
                             lambda e: (self.fail("Could not start", e), stop()))

        def failed(err: BaseException) -> None:
            stop()
            if isinstance(err, ManualActionRequired):
                if not (on_manual and on_manual(str(err), err.url)):
                    self.manual(parent, str(err), err.url)
            else:
                self.fail("Could not prepare the download", err)
        self.bridge.call(self.core.prepare_download(game_id, method_index), prepared, failed, owner=parent)

    def start_download_set(self, parent: QWidget, game_id: str, indices: list[int], label_text: str,
                           on_done=None, ask: bool = False, total: int | None = None, on_stop=None) -> None:
        """All parts of a multi-part archive: the options are settled once, then every part is queued with them.
        ``total``: the size of all parts together, so the room is checked for all of them."""
        if not indices:
            return
        self.toasts.show("Preparing download…", f"{label_text}: {len(indices)} parts.")

        def failed(title: str, err: BaseException) -> None:
            self.fail(title, err)
            if on_stop:
                on_stop()

        def queue_rest(v: dict, rest: list[int], queued: list[dict]) -> None:
            if not rest:
                self.toasts.show("All parts queued", f"{len(queued)} parts — the game is extracted once the last "
                                                     "part has downloaded.", "success")
                for s in queued:
                    self.download_added.emit(s)
                if on_done:
                    on_done(queued)
                return

            def prepared(prep: dict) -> None:
                self.bridge.call(self.core.start_prepared(prep["token"], v["dest_dir"], auto_extract=v["auto_extract"],
                                                          extract_dest=v["extract_dest"]),
                                 lambda snap: queue_rest(v, rest[1:], queued + [snap]),
                                 lambda e: failed(f"Could not queue part {len(queued) + 1}", e))
            self.bridge.call(self.core.prepare_download(game_id, rest[0]), prepared,
                             lambda e: failed(f"Could not prepare part {len(queued) + 1}", e))

        def first(prep: dict) -> None:
            if total:
                size = prep.get("size")
                prep = dict(prep, size=total)
                if size and prep.get("install_size") and prep.get("install_size_guessed"):
                    prep["install_size"] = int(prep["install_size"] / size * total)    # (guessed from one part)
            v = self._download_values(parent, prep, ask)
            if v is None:
                if on_stop:
                    on_stop()
                return
            self.bridge.call(self.core.start_prepared(prep["token"], v["dest_dir"], selected_files=v["selected_files"],
                                                      auto_extract=v["auto_extract"], extract_dest=v["extract_dest"]),
                             lambda snap: queue_rest(v, indices[1:], [snap]),
                             lambda e: failed("Could not start", e))
        self.bridge.call(self.core.prepare_download(game_id, indices[0]), first,
                         lambda e: failed("Could not prepare the download", e), owner=parent)

    def _added(self, snap: dict, on_done, folder: str = "") -> None:
        self.toasts.show("Added to downloads", snap["title"] + (f" goes into {folder}" if folder else ""), "success")
        self.download_added.emit(snap)
        if on_done:
            on_done(snap)

    def manual(self, parent: QWidget, reason: str, url: str) -> None:
        box = QMessageBox(parent)
        box.setIcon(QMessageBox.Information)
        box.setWindowTitle("Browser required")
        box.setText("This download has to be completed in your web browser.")
        box.setInformativeText(f"{reason}\n\nAfter the browser gives you the final file link you can paste it in "
                               f"Downloads → Add download, or import the downloaded archive in Library.")
        open_btn = box.addButton("Open in browser", QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Close)
        box.exec()
        if box.clickedButton() is open_btn:
            open_url(url)

    def import_downloaded(self, parent: QWidget, game, on_done=None) -> None:
        """Pick a file the user downloaded in the browser and add it to the library for ``game``."""
        start = Path.home() / "Downloads"
        if not start.is_dir():
            start = Path(self.settings.get("download_dir") or Path.home())
        path, _ = QFileDialog.getOpenFileName(
            parent, f"Choose the file you downloaded for {game.title}", str(start),
            "Archives (*.zip *.7z *.rar *.tar *.gz *.xz *.bz2 *.001);;All files (*)")
        if not path:
            return
        if game.extra.get("sha256"):
            self.toasts.show("Checking the file…", "Comparing its SHA-256 with the value the site publishes.")

        def done(r: dict) -> None:
            how = {True: "SHA-256 matches the site's published value.", None: "The site publishes no checksum.",
                   False: "Imported without a matching checksum."}[r["verified"]]
            pw = game.extra.get("archive_password") or theme.source_password(game.source)
            if r["extracting"]:
                how += f" Extracting now with the password “{pw}”…" if pw else " Extracting now…"
            elif pw:
                how += f" Archive password: {pw}"
            self.toasts.show("Imported into the library", f"{r['title']} — {how}", "success")
            if on_done:
                on_done(r)

        def failed(err: BaseException, retry=True) -> None:
            from ezgd.core.app_core import ChecksumMismatchError
            if not isinstance(err, ChecksumMismatchError) or not retry:
                self.fail("Could not import", err)
                return
            box = QMessageBox(parent)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("Checksum does not match")
            box.setText("This file is not the one published on the game's page.")
            box.setInformativeText(f"{err}\n\nRe-download it, or import it anyway if you are sure (for example a "
                                   "newer build than the page lists).")
            anyway = box.addButton("Import anyway", QMessageBox.DestructiveRole)
            box.addButton(QMessageBox.Cancel)
            box.exec()
            if box.clickedButton() is anyway:
                self.bridge.call(self.core.import_downloaded_file(game.id, path, verify=False), done,
                                 lambda e: failed(e, False))
        self.bridge.call(self.core.import_downloaded_file(game.id, path), done, failed)

    def add_download_dialog(self, parent: QWidget, initial: str = "", torrent: str = "") -> None:
        dlg = AddDownloadDialog(self.settings, parent, initial, torrent)
        if dlg.exec() != AddDownloadDialog.Accepted:
            return
        v = dlg.values()
        if v["torrent"]:
            coro = self.core.add_torrent_file(v["torrent"], v["dest_dir"], auto_extract=v["auto_extract"])
        else:
            coro = self.core.add_link(v["link"], v["dest_dir"], v["title"], v["auto_extract"])
        self.bridge.call(coro, lambda snap: self._added(snap, None),
                         lambda e: self.fail("Could not add the download", e))

    # --------------------------------------------------------------- launch
    on_launch = None                     # (entry id) → the main window: the user starts this game now

    def launch_requested(self, entry_id: int) -> None:
        if self.on_launch is not None:
            try:
                self.on_launch(entry_id)
            except Exception:
                pass

    def launch(self, parent: QWidget, entry, *, confirm=None, couch: bool = False, started=None,
               failed=None, require_steam=False) -> None:
        """Play ``entry``. Couch mode passes ``confirm(entry, plan, proceed)`` (its own full-screen question instead
        of a desktop dialog), ``couch=True`` (never asks to restart Steam: plays right away) and callbacks for when
        the game was started or could not be."""
        self.launch_requested(entry.id)

        def go() -> None:
            if require_steam:
                self.bridge.call(self.core.library_call("launch_via_steam", entry.id),
                                 lambda _: self.toasts.show("Steam verification", "Play normally to check this setup."),
                                 lambda err: self.fail("Could not verify through Steam", err), owner=parent)
                return
            self.bridge.call(self.core.library_call("steam_overlay_status", entry.id),
                             lambda st: self._start(parent, entry, st, couch, started, failed),
                             lambda _e: self._start(parent, entry, {"use": False, "steam_running": True}, couch,
                                                    started, failed))

        def got_plan(plan) -> None:
            need = (not entry.executable_trusted) or self.settings.get("confirm_before_launch", True)
            if need and confirm is not None:
                confirm(entry, plan, go)
                return
            if need:
                dlg = ConfirmLaunchDialog(entry.title, entry.executable, plan.description, entry.executable_trusted,
                                          parent, before=[c.display() for c in plan.pre],
                                          after=[c.display() for c in plan.post], script=plan.shell_script)
                if dlg.exec() != ConfirmLaunchDialog.Accepted:
                    return
            go()

        def no_plan(e: BaseException) -> None:
            self.fail("Cannot launch yet", e)
            if failed:
                failed(e)
        preview = ({"launch_method": "auto"},) if require_steam and entry.launch_method == "steam" else ()
        self.bridge.call(self.core.library_call("launch_plan", entry.id, *preview), got_plan, no_plan, owner=parent)

    def _start(self, parent: QWidget, entry, st: dict, couch: bool = False, started=None, failed=None) -> None:
        """Play: through Steam when it can be (the Steam overlay only appears in games Steam starts), else directly."""
        def ok_started() -> None:
            if started:
                started(entry)

        def not_started(e: BaseException) -> None:
            self.fail("Could not launch", e)
            if failed:
                failed(e)

        def direct(note: str = "") -> None:
            if st.get("needs_steam") and not st.get("steam_running"):
                st["steam_running"] = True          # once
                self.toasts.show("Starting Steam first", f"{entry.title} uses OnlineFix, which needs Steam running "
                                 "and signed in — the game starts as soon as Steam is up.", "info")
                self.bridge.call(self.core.library_call("start_steam"),
                                 lambda ok: direct(note) if ok else (
                                     self.toasts.show("Steam did not start", "Starting the game anyway — if it "
                                                      "does not go online, start Steam and press Play again.",
                                                      "warning"), direct(note)),
                                 lambda e: direct(note))
                return
            self.bridge.call(self.core.library_call("launch", entry.id, True),
                             lambda p: (self.toasts.show("Game started", entry.title + (f" — {note}" if note else ""),
                                                         "success"), ok_started()),
                             not_started)

        def via_steam(r=None) -> None:
            skipped = (r or {}).get("skipped") if isinstance(r, dict) else None
            if skipped:
                names = ", ".join(f"{x['title']} (as “{x['in_steam_as']}”)" for x in skipped[:4])
                self.toasts.show("Already in Steam — not added twice", names + (" …" if len(skipped) > 4 else ""),
                                 "info")
                mine = next((x for x in skipped if x["title"] == entry.title), None)
                if mine is not None:                # this game itself: Steam has it under another entry
                    return direct(f"Steam already has it as “{mine['in_steam_as']}”")
            why = ("Steam keeps a Steam Controller's gamepad only in OnlineFix games it starts itself."
                   if st.get("for_pad") else "with the Steam overlay (Shift+Tab in the game).")
            self.bridge.call(self.core.library_call("launch_via_steam", entry.id),
                             lambda _p: (self.toasts.show("Starting through Steam", f"{entry.title} — {why}",
                                                          "success"), ok_started()),
                             lambda e: (self.toasts.show("Steam did not take it", f"{e} — starting it directly.",
                                                         "warning"), direct()))

        if st.get("use") and st.get("add_only"):
            return self._add_then_play(parent, entry, st, couch, direct)
        if not st.get("use"):
            if st.get("in_steam_as") and entry.id not in self._told_in_steam:
                self._told_in_steam.add(entry.id)       # (once per session)
                return direct(f"Steam already has it as “{st['in_steam_as']}”, so it was not added a second time "
                              "(friends-list overlay)")
            return direct()
        if st.get("ready"):
            return via_steam()
        if couch and st.get("steam_running"):
            # couch mode never closes or restarts Steam: the game starts with the friends-list overlay
            return direct()
        if not st.get("steam_running"):          # Steam is closed: add the games to it now, then start through it
            self.bridge.call(self.core.library_call("prepare_steam_shortcuts", False), via_steam,
                             lambda e: (self.fail("Could not add the game to Steam", e), direct()))
            return
        box = QMessageBox(parent)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle("Steam overlay")
        box.setText(f"Start “{entry.title}” with the full Steam overlay?")
        box.setInformativeText(
            "The full overlay (Shift+Tab any time: friends, chat, browser, screenshots, Steam Input) needs Steam to "
            "start the game itself, so the app adds your games to Steam as non-Steam games — they still start with "
            "this app's Proton setup and fixes. Steam only reads that list when it starts, so it is closed and "
            "opened again now. Steam's list is checked and backed up first, and put back automatically if Steam "
            "does not start normally afterwards.\n\n"
            "Close any game that is running in Steam first.")
        restart = box.addButton("Restart Steam and play (full overlay)", QMessageBox.AcceptRole)
        without = box.addButton("Just play (friends list only)", QMessageBox.RejectRole)
        never = box.addButton("Never start games through Steam", QMessageBox.DestructiveRole)
        box.setDefaultButton(restart)
        box.exec()
        clicked = box.clickedButton()
        if clicked is restart:
            self.toasts.show("Restarting Steam…", "Adding your games to Steam, then starting "
                             f"{entry.title} through it.", "info")
            self.bridge.call(self.core.library_call("prepare_steam_shortcuts", True), via_steam,
                             lambda e: (self.fail("Could not add the game to Steam", e), direct()))
        elif clicked is never:
            self.settings["launch_through_steam"] = False
            self.bridge.call(self.core.set_setting("launch_through_steam", False))
            direct("you can switch the Steam overlay back on in Settings")
        elif clicked is without:
            direct()

    def _add_then_play(self, parent: QWidget, entry, st: dict, couch: bool, direct) -> None:
        """Our overlay: the game goes into Steam's library, but starts here (see steam_overlay_status). Steam reads
        its list only when it starts, so the games are added while it is closed — or, once a session, after asking
        to restart it (never from couch mode)."""
        if st.get("ready"):
            return direct()

        def added(r=None) -> None:
            skipped = (r or {}).get("skipped") if isinstance(r, dict) else None
            if skipped:
                names = ", ".join(f"{x['title']} (as “{x['in_steam_as']}”)" for x in skipped[:4])
                self.toasts.show("Already in Steam — not added twice", names + (" …" if len(skipped) > 4 else ""),
                                 "info")
            # Steam is started (and waited for) before the game: it must come up to keep the list (else the safety
            # watch puts the old one back), and our overlay and the controller's game layout need it running
            self.toasts.show("Starting Steam…", f"{entry.title} starts as soon as Steam is up.", "info")
            st["steam_running"] = True
            self.bridge.call(self.core.library_call("start_steam"), lambda _ok: direct(), lambda _e: direct())

        def not_added(e: BaseException) -> None:
            self.fail("Could not add the game to Steam", e)
            direct()
        if not st.get("steam_running"):
            self.bridge.call(self.core.library_call("prepare_steam_shortcuts", False), added, not_added)
            return
        if couch or entry.id in self._told_in_steam:
            return direct()
        self._told_in_steam.add(entry.id)            # (asked once per session)
        box = QMessageBox(parent)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle("Add to Steam")
        box.setText(f"Add “{entry.title}” to Steam?")
        box.setInformativeText(
            "Your games go into Steam's library as non-Steam games (they start with this app's Proton setup and "
            "fixes). Play here still starts them directly; the app's quick menu opens instead of Steam's overlay. "
            "Steam only reads that list when it starts, so it is closed and opened again now; its list is checked "
            "and backed up first, and put back automatically if Steam does not start normally.\n\n"
            "Close any game that is running in Steam first.")
        restart = box.addButton("Restart Steam, add and play", QMessageBox.AcceptRole)
        later = box.addButton("Just play", QMessageBox.RejectRole)
        never = box.addButton("Never add games to Steam", QMessageBox.DestructiveRole)
        box.setDefaultButton(restart)
        box.exec()
        clicked = box.clickedButton()
        if clicked is restart:
            self.toasts.show("Restarting Steam…", f"Adding your games to Steam, then starting {entry.title}.",
                             "info")
            self.bridge.call(self.core.library_call("prepare_steam_shortcuts", True), added, not_added)
        elif clicked is never:
            self.settings["launch_through_steam"] = False
            self.bridge.call(self.core.set_setting("launch_through_steam", False))
            direct()
        elif clicked is later:
            direct()

    def reconnect_controller(self, entry_id: int) -> None:
        self.bridge.call(self.core.library_call("reconnect_controller", entry_id),
                         lambda message: self.toasts.show("Steam Input", message, "info"),
                         lambda err: self.toasts.show("Steam Input", str(err), "warning"))

    # --------------------------------------------------------------- report
    def report(self, parent: QWidget, source: str, url: str | None, details: str) -> None:
        dlg = ReportDialog(source, url, details, parent)
        if dlg.exec() != ReportDialog.Accepted:
            return
        v = dlg.values()

        def saved(path: str) -> None:
            box = QMessageBox(parent)
            box.setWindowTitle("Report saved")
            box.setText(f"The report was saved to:\n{path}")
            open_btn = box.addButton("Open folder", QMessageBox.AcceptRole)
            box.addButton(QMessageBox.Close)
            box.exec()
            if box.clickedButton() is open_btn:
                open_folder(path)
        self.bridge.call(self.core.report_problem(v["source"], v["kind"], v["url"], v["message"], v["comment"]),
                         saved, lambda e: self.fail("Could not save the report", e))

    # --------------------------------------------------------------- errors
    def fail(self, title: str, err: BaseException) -> None:
        log.info("%s: %s", title, err)
        self.toasts.show(title, error_text(err), "error")
