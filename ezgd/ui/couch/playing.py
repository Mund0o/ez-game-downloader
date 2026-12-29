"""Starting a game from couch mode, knowing that it runs, and closing it."""

from __future__ import annotations

import time
from typing import Callable, TYPE_CHECKING

from PySide6.QtCore import QTimer

from ezgd.ui.couch.game_state import explanation
from ezgd.ui.couch.overlay import Overlay
from ezgd.ui.couch.part import CouchPart
from ezgd.ui.couch.words import playtime

if TYPE_CHECKING:
    from ezgd.ui.couch.window import CouchWindow
STARTING_WINDOW = 90.0                    # a game started this recently may still be on its way (Steam is slow)


class Playing(CouchPart):
    def __init__(self, w: CouchWindow):
        super().__init__(w)
        self.launching = False                             # Play was pressed; the game is not running yet
        self.launched: set[int] = set()          # games started from couch mode (the ✕ closes these)
        self.launch_at: dict[int, float] = {}   # when each was started (monotonic)
        self.pending_kill: set[int] = set()      # left while these were still starting: the main window closes them
        self.closing_watchdog: QTimer | None = None

    def shut(self) -> None:
        if self.closing_watchdog is not None:
            self.closing_watchdog.stop()

    def game_state(self, payload: dict) -> None:
        gid = payload.get("id")
        if gid is None:
            return
        if "suspended" in payload and payload.get("running"):    # frozen / continued (quick menu): no new start
            (self.w.suspended.add if payload["suspended"] else self.w.suspended.discard)(gid)
            if not payload["suspended"]:
                self.w.in_front.last_game = gid
            self.w.update()
            return
        if payload.get("running"):
            self.w.in_front.last_game = gid
            if self.w.quick is not None and self.w.quick.isVisible():
                self.w.quick.target_running(gid)            # switched to from the quick menu: it is up
            ours = gid in self.launched or gid in self.launch_at     # started here (the "started" answer can
            if ours:                                                  # come after this — the launch flag then
                self.launched.add(gid)                                # stayed on for the whole game)
            self.launch_at.pop(gid, None)                # it has started: no longer "on its way" (the ✕ must not
            #                                               note a game that ran and ended as one to close later)
            from ezgd.ui import steam_bpm
            if not self.w.in_front.bpm_timer.isActive() and self.w.in_front.own_overlay() and steam_bpm.steam_running():
                self.w.in_front.bpm_timer.start()                   # Steam may take the guide button (Steam Input)
            self.w.running.add(gid)
            if gid in self.launched:
                # the splash stays (and stays on top) until the game's window takes the focus — then couch mode
                # steps aside at once (changeEvent); if that never happens, it does after a while anyway
                self.launching = False
                self.w.in_front.refocus.stop()
                if self.w.overlay is not None and self.w.overlay.tag == "starting":
                    self.w.overlay.text = "Have fun!"
                self.w.in_front.minimize_timer.start(12_000)
        else:
            self.w.running.discard(gid)
            self.w.suspended.discard(gid)
            self.launch_at.pop(gid, None)
            if self.w.background and gid not in self.launched and not (self.w.quick and self.w.quick.isVisible()):
                # (the desktop game ended: nothing to keep)
                QTimer.singleShot(400, self.w, self.w.in_front.dismiss_background)
            if gid in self.launched:
                self.w.in_front.minimize_timer.stop()
                played = int(payload.get("played") or 0)
                self.w.in_front.come_back()
                e = next((x for x in self.w.entries if x.id == gid), None)
                if e is not None and played >= 60:
                    self.w.toasts.show("Welcome back", f"{e.title}: {playtime(played).replace(' played', '')} "
                                       "this session.", "success")
        self.w.update()

    def buttons(self) -> list[tuple[str, Callable[[], None], str]]:
        e = self.w._focused_entry()
        if e is None:
            return []
        if e.id in self.w.suspended:
            return [("▶  RESUME", lambda e=e: self.w.in_front.go_to_game(e), "play"),
                    ("■  QUIT", lambda e=e: self.ask_stop(e),
                     "stop"), ("MANAGE", self.w.game_menu.open_focused, "ghost")]
        if e.id in self.w.running:
            return [("▶  BACK TO GAME", lambda e=e: self.w.in_front.go_to_game(e), "play"),
                    ("■  STOP", lambda e=e: self.ask_stop(e), "stop"),
                    ("MANAGE", self.w.game_menu.open_focused, "ghost")]
        elif self.w.ready(e):
            first = ("▶  PLAY", lambda e=e: self.play(e), "play")
        else:
            first = ("FINISH SETUP", lambda e=e: self.w.open_setup(e), "primary")     # every step, one button
        return [first, ("MANAGE", self.w.game_menu.open_focused, "ghost")]

    def primary(self, e) -> None:
        if e.id in self.w.running:
            self.w.in_front.go_to_game(e)                         # (quit: STOP, Manage, or the quick menu)
        elif self.w.ready(e):
            self.play(e)
        else:
            self.w.open_setup(e)                         # the checklist to Play, one button for the next step

    def explain(self, e) -> None:
        st = self.w.state_text(e)
        self.w.menus.show(e.title, f"{st}. {explanation(st)}", [("OK", self.w.menus.close, "primary"),
                                                       ("Manage", self.w.game_menu.open_focused, "ghost")])

    def starting_text(self) -> str:
        guide = self.w.prompts.labels(self.w.pad_family or "generic")["home"]
        if self.w.in_front.own_overlay() and (self.w.pads.names() or self.w.pads.steam_as_keys()):
            return (f"The game opens in a moment. Press {guide} for the quick menu — friends, chat and invites are "
                    "there.")
        return "The game opens in a moment."            # (Steam's overlay is the one over the game: no quick menu)

    def play(self, e) -> None:
        if e.id in self.w.running:
            return
        self._launch_entry = e
        self.w.overlay = Overlay(f"Starting {e.title}…", self.starting_text(), busy=True, tag="starting",
                                 cancel=self.w.menus.close)

        def confirm(entry, plan, proceed) -> None:
            def go() -> None:
                self.w.overlay = Overlay(f"Starting {entry.title}…", self.starting_text(), busy=True,
                                         tag="starting", cancel=self.w.menus.close)
                self.w.update()
                proceed()
            lines = [("Runs with", plan.description)]
            if not entry.executable_trusted:
                lines.append(("First start", "This file has not been started by the app before. Only play games "
                              "you trust."))

            def cancel() -> None:
                self.launch_at.pop(entry.id, None)           # not started after all
                self.launching = False
                self.w.menus.close()
            self.w.overlay = Overlay(f"Play {entry.title}?", "", [("▶  PLAY", go, "play"), ("Cancel", cancel, "ghost")],
                                     lines=lines + [("File", entry.executable or "")], cancel=cancel)
            self.w.update()

        def started(entry) -> None:
            self.launched.add(entry.id)
            self.launch_at[entry.id] = time.monotonic()
            if self.w._exiting:
                return
            QTimer.singleShot(20_000, self.w, lambda i=entry.id: self._clear_starting(i))

        def failed(_err) -> None:
            self.launch_at.pop(e.id, None)
            self.launching = False
            if self.w._exiting:
                return
            if self.w.overlay is not None and self.w.overlay.tag == "starting":
                self.w.overlay = None
            self.w.update()
        self.launch_at[e.id] = time.monotonic()          # from now on the ✕ treats it as (about to be) running
        self.launching = True
        self.w.wc.keep_above(True)                         # Steam's windows stay behind the splash
        QTimer.singleShot(int(STARTING_WINDOW * 1000), self.w, self.launch_over)
        self.actions.launch(self.w, e, confirm=confirm, couch=True, started=started, failed=failed)
        self.w.update()

    def launch_over(self) -> None:
        """Nothing has shown up for a while (or the game runs): stop holding the focus."""
        if self.launching:
            self.launching = False
            self.w.in_front.refocus.stop()

    def _clear_starting(self, entry_id: int) -> None:
        if self.w._exiting:
            return
        if self.w.overlay is not None and self.w.overlay.tag == "starting":
            self.w.overlay = None
            if entry_id not in self.w.running:
                self.w.toasts.show("The game has not shown up yet", "If nothing opens, try Manage → Fix problems.",
                                   "warning")
            self.w.update()

    def ask_stop(self, e) -> None:
        self.w.overlay = Overlay(f"Quit {e.title}?", "The game is closed like with Stop in the Library — progress "
                                 "the game has not saved is lost.",
                                 [("Quit game", lambda e=e: self.stop([e.id], then_exit=False), "danger"),
                                  ("Cancel", self.w.menus.close, "ghost")], focus=1, cancel=self.w.menus.close)

    def request_exit(self) -> None:
        """The ✕: leave couch mode. Games started from couch mode are closed first (after asking)."""
        if self.w._exiting or (self.w.overlay is not None and self.w.overlay.tag == "closing"):
            return
        self.w.keyboard = None
        playing_ids = sorted(i for i in self.launched if i in self.w.running)
        starting_ids = self.starting_ids()
        if not playing_ids and not starting_ids:
            self.finish_exit()
            return
        names = ", ".join(e.title for e in self.w.entries if e.id in set(playing_ids) | starting_ids) or "the game"
        text = "Leaving couch mode closes the game you started here — progress it has not saved is lost."
        if starting_ids and not playing_ids:
            text = "It is still starting — it is closed as soon as it appears, then couch mode closes."
        self.w.in_front.come_back()
        self.w.overlay = Overlay(f"Quit {names}?", text,
                                 [("Quit game and leave", lambda ids=playing_ids: self.stop(ids, then_exit=True),
                                   "danger"), ("Cancel", self.w.menus.close, "ghost")], focus=1,
                                 cancel=self.w.menus.close, tag="exit")
        self.w.update()

    def starting_ids(self) -> set[int]:
        """Games started from couch mode a moment ago that are not running yet (Steam can take a while)."""
        now = time.monotonic()
        return {i for i, t in self.launch_at.items() if i not in self.w.running and now - t < STARTING_WINDOW}

    def stop(self, ids: list[int], then_exit: bool) -> None:
        if not ids:
            if then_exit:
                self.finish_exit(close_starting=True)
            return
        titles = ", ".join(e.title for e in self.w.entries if e.id in ids) or "the game"
        self.w.overlay = Overlay(f"Closing {titles}…", "Asking the game to quit; whatever is left of it after a few "
                                 "seconds is closed by force.", busy=True, tag="closing")
        self.w.update()
        results: dict[int, dict] = {}
        if self.closing_watchdog is not None:
            self.closing_watchdog.stop()
        self.closing_watchdog = QTimer(self.w)
        self.closing_watchdog.setSingleShot(True)
        self.closing_watchdog.timeout.connect(lambda: self._stop_finished(ids, results, then_exit, timed_out=True))
        self.closing_watchdog.start(45_000)

        def one(i: int, r) -> None:
            results[i] = r if isinstance(r, dict) else {"stopped": False, "left": [], "error": str(r)}
            if len(results) == len(ids):
                self._stop_finished(ids, results, then_exit)
        for i in ids:
            self.bridge.call(self.bridge.core.library_call("stop_completely", i),
                             lambda r, i=i: one(i, r), lambda err, i=i: one(i, err), owner=self.w)

    def _stop_finished(self, ids: list[int], results: dict, then_exit: bool, timed_out: bool = False) -> None:
        if self.closing_watchdog is not None:
            self.closing_watchdog.stop()
            self.closing_watchdog = None
        if self.w.overlay is None or self.w.overlay.tag != "closing":
            return                                   # already handled (watchdog vs. answer)
        failed = [i for i in ids if not (results.get(i) or {}).get("stopped")]
        for i in ids:
            if i not in failed:
                self.w.running.discard(i)
                self.launched.discard(i)
        if not failed and not self.w.background:
            self.w.overlay = None
            if then_exit:
                self.finish_exit(close_starting=True)
            else:
                self.w.toasts.show("Game closed", "", "success")
            self.w.update()
            return
        names = ", ".join(e.title for e in self.w.entries if e.id in failed) or "The game"
        left = sorted({p for i in failed for p in (results.get(i) or {}).get("left", [])})
        why = "it is still closing after 45 seconds" if timed_out else \
            (f"process{'es' if len(left) != 1 else ''} {', '.join(map(str, left[:6]))} would not stop" if left
             else (results.get(failed[0]) or {}).get("error") or "it did not stop") if failed else ""
        if self.w.background:                              # quit from the quick menu of a desktop start: the desktop
            self.w.overlay = None                          # app says how it went (this couch mode is never shown)
            if failed:
                self.actions.toasts.show(f"{names} could not be closed completely", f"{why[0].upper()}{why[1:]}.",
                                         "error")
            else:
                self.actions.toasts.show("Game closed", "", "success")
            self.w.in_front.back_to_desktop()
            return
        buttons = [("Try again", lambda: self.stop(failed, then_exit), "danger")]
        if then_exit:
            buttons.append(("Leave anyway", self.finish_exit, "ghost"))
        buttons.append(("Cancel", self.w.menus.close, "ghost"))
        self.w.overlay = Overlay(f"{names} could not be closed completely", f"{why[0].upper()}{why[1:]}.", buttons,
                                 cancel=self.w.menus.close)
        self.w.update()

    def finish_exit(self, close_starting: bool = False) -> None:
        """Close couch mode. ``close_starting``: the user chose to quit the games started here — those still on
        their way are handed to the main window, which closes them when they appear."""
        if close_starting:
            self.pending_kill = self.starting_ids()
        self.w._exiting = True
        self.w.overlay = None
        self.w.keyboard = None
        self.w.close()
