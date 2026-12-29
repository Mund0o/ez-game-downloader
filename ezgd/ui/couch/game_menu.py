"""Everything the desktop Library can do with a game, as one menu."""

from __future__ import annotations

import os
from pathlib import Path

from ezgd.platform import IS_WINDOWS
from ezgd.ui import theme
from ezgd.ui.couch.keyboard import Keyboard
from ezgd.ui.couch.part import CouchPart
from ezgd.ui.couch.words import playtime
from ezgd.ui.widgets.common import relative_time


class GameMenu(CouchPart):
    def organize(self, e, **kw) -> None:
        def done(_r) -> None:
            self.w.menus.close()
            if kw.get("favorite") is not None:
                self.w.toasts.show("Added to your favourites" if kw["favorite"] else "Removed from your favourites",
                                   e.title, "success" if kw["favorite"] else "info")
            if kw.get("hidden"):
                self.w.toasts.show("Hidden from the Library", f"{e.title} — show it again on the desktop "
                                   "(Library → Hidden games).")
        self.bridge.call(self.bridge.core.library_call("organize", e.id, **kw), done,
                         lambda err: self.w.menus.message("Could not change that", str(err)), owner=self.w)

    def open_focused(self) -> None:
        e = self.w._focused_entry()
        if e is None:
            return
        self.open(e)

    def open(self, e) -> None:
        """Everything the desktop Library can do with a game, as one menu."""
        lines = [("Status", self.w.state_text(e)), ("Play time", playtime(e.playtime_seconds).replace(" played", "")),
                 ("Last played", relative_time(e.last_played_at) if e.last_played_at else "Never"),
                 ("From", theme.source_name(e.source) if e.source else "Imported")]
        rel = e.release or {}
        if rel.get("version"):
            v = rel["version"]
            if rel.get("status") == "update" and rel.get("latest"):
                v += f"  →  {rel['latest']} available"
            lines.append(("Version", v))
        rows: list[tuple] = []
        if e.id in self.w.running:
            rows.append(("▶  Resume the game" if e.id in self.w.suspended else "▶  Back to the game",
                         lambda e=e: (self.w.menus.close(), self.w.in_front.go_to_game(e)), "play", ""))
            rows.append(("■  Stop the game", lambda e=e: self.w.playing.ask_stop(e), "danger", ""))
        elif self.w.ready(e):
            rows.append(("▶  Play", lambda e=e: (self.w.menus.close(), self.w.playing.play(e)), "play", ""))
        if not self.w.ready(e) and e.id not in self.w.running:
            rows.append(("Finish setup", lambda e=e: (self.w.menus.close(), self.w.open_setup(e)), "primary",
                         "Every step to Play, one button at a time"))
        if e.id not in self.w.running:
            if rel.get("updating"):
                rows.append(("Continue the update", lambda e=e: self.update_game(e), "primary",
                             "Download the new version from the game's page"))
                rows.append(("Cancel the update", lambda e=e: self._cancel_update(e), "ghost", ""))
            elif rel.get("status") == "update" and rel.get("latest") and e.game_id:
                rows.append((f"Update to {rel['latest']}", lambda e=e: self.update_game(e), "primary",
                             f"You have {rel.get('version') or 'an older version'} — saves are backed up first"))
            if e.status.value in ("installed", "extracted", "broken") and (e.install_path or e.download_path):
                rows.append(("Choose the game file", lambda e=e: self.w.installing.choose_executable(e), "ghost",
                             "Which program Play starts"))
            rows.append(("Fix problems", lambda e=e: self.w.repairing.fix_game(e), "ghost",
                         "Finds out why it does not start and repairs it (may test-start the game)"))
        rows.append(("Game settings", lambda e=e: (self.w.menus.close(), self.w.open_game_settings(e)), "ghost",
                     "Launch file and options" if IS_WINDOWS else
                     "Proton version, FPS limit, MangoHud, GameMode, launch options, every fix"))
        if e.executable and e.id not in self.w.running:
            rows.append(("See what's wrong", lambda e=e: self.w.repairing.diagnose_list(e), "ghost",
                         "Every finding of the debugging assistant, each with its fix"))
        rows.append(("☆  Remove from favourites" if e.favorite else "★  Add to favourites",
                     lambda e=e: self.organize(e, favorite=not e.favorite), "ghost", "Favourites come first"))
        order = dict(self.w.library_tab.LIBRARY_SORTS).get(self.actions.settings.get("couch_library_sort") or "title",
                                                           "")
        rows.append((f"Library order: {order}", lambda: (self.w.menus.close(), self.w.library_tab.next_order()),
                     "ghost",
                     "A changes it"))
        rows.append(("Collections…", lambda e=e: self._collections(e), "ghost",
                     ", ".join(e.collections) if e.collections else "Group games your way"))
        rows.append(("Rename…", lambda e=e: self._rename(e), "ghost", ""))
        rows.append(("Back up saves now", lambda e=e: self._backup(e), "ghost", ""))
        rows.append(("Restore saves…", lambda e=e: self.restore_saves(e), "ghost", "Put an earlier backup back"))
        if e.game_id:
            rows.append(("Open the game's page", lambda e=e: self._open_entry_page(e), "ghost",
                         "Download options, other sites"))
        if e.game_id:
            rows.append(("Check for an update", lambda e=e: self._check_update_of(e), "ghost",
                         "Reads the game's page again"))
        if (e.setup or {}).get("state"):
            rows.append(("Check the repack's files", lambda e=e: self.w.installing.verify_repack(e), "ghost",
                         "Compares them with the repack's checksums"))
        if e.executable:
            rows.append(("Add to Steam as a non-Steam game", lambda e=e: self._add_to_steam(e), "ghost",
                         "Shows up in Steam's library (Steam picks it up after a restart)"))
            if not e.executable.lower().endswith((".exe", ".bat", ".msi")) and not os.access(e.executable, os.X_OK):
                rows.append(("Allow running this file", lambda e=e: self._allow_exec(e), "ghost",
                             "A Linux program without permission to run"))
        if e.status.value in ("downloaded", "extracted"):
            rows.append(("Mark as installed", lambda e=e: self.w.installing.mark_installed(e), "ghost",
                         "The files are already where they belong"))
        if e.id not in self.w.running:
            rows.append(("Hide from the Library", lambda e=e: self.organize(e, hidden=True), "ghost",
                         "Out of sight here and on the desktop until shown again"))
            rows.append(("Remove from the Library…", lambda e=e: self._remove_keep_files(e), "ghost",
                         "Keeps the game's files on disk"))
            rows.append(("Uninstall…", lambda e=e: self.uninstall(e), "danger", ""))
        rows.append(("Close", self.w.menus.close, "ghost", ""))
        self.w.menus.menu(e.title, rows, lines=lines)
        self.w.overlay.tag = "details"
        self.bridge.call(self.bridge.core.library_call("save_backups", e.id),
                         lambda r, e=e: self._details_saves(e, r), lambda _err: None, owner=self.w)

    def _details_saves(self, e, r: dict) -> None:
        if self.w.overlay is None or self.w.overlay.tag != "details" or self.w.overlay.title != e.title:
            return
        b = r.get("backups") or []
        text = f"{len(b)} backup{'s' if len(b) != 1 else ''}, newest {relative_time(b[0]['created'])}" if b else \
            ("None yet — made automatically after you play" if r.get("supported") else "Not available on this system")
        self.w.overlay.lines.append(("Save backups", text))
        self.w.update()

    def _backup(self, e) -> None:
        self.w.menus.close()
        self.w.toasts.show("Backing up saves…", e.title)

        def done(b) -> None:
            self.w.toasts.show("Saves backed up" if b else "Nothing new to back up",
                               f"{e.title}: {b['files']} file(s)." if b else e.title, "success" if b else "info")
        self.bridge.call(self.bridge.core.library_call("backup_saves", e.id, "manual"), done,
                         lambda err: self.w.toasts.show("Could not back up", str(err), "error"), owner=self.w)

    def restore_saves(self, e) -> None:
        self.w.menus.busy("Looking for save backups…", e.title)

        def got(r: dict) -> None:
            backups = r.get("backups") or []
            if not backups:
                self.w.menus.message("No save backups yet", "Backups are made after you play and before updates or "
                                                            "uninstalls (if that is switched on in Settings).")
                return
            rows = [(f"{relative_time(b['created'])} — {b['reason_text']}",
                     lambda b=b: self._confirm_restore(e, b), "ghost",
                     f"{b['files']} file(s) · {', '.join(b.get('folders') or [])[:80]}") for b in backups[:20]]
            rows.append(("Close", self.w.menus.close, "ghost", ""))
            self.w.menus.menu(f"Restore saves — {e.title}", rows,
                              text="The saves you have now are backed up first, so this "
                                                                       "can be undone.")
        self.bridge.call(self.bridge.core.library_call("save_backups", e.id), got,
                         lambda err: self.w.menus.message("Could not list the backups", str(err)), owner=self.w)

    def _confirm_restore(self, e, b: dict) -> None:
        def go() -> None:
            self.w.menus.busy("Restoring saves…", e.title)
            self.bridge.call(self.bridge.core.library_call("restore_save_backup", e.id, b["path"]),
                             lambda res: (self.w.menus.close(), self.w.toasts.show(
                                   "Saves restored", f"{res['files']} file(s) put back.", "success")),
                             lambda err: self.w.menus.message("Could not restore", str(err)), owner=self.w)
        if e.id in self.w.running:
            self.w.menus.message("Quit the game first", "Saves cannot be restored while the game is running.")
            return
        def delete() -> None:
            self.bridge.call(self.bridge.core.library_call("delete_save_backup", e.id, b["path"]),
                             lambda _r: (self.w.menus.close(), self.w.toasts.show("Backup deleted", e.title)),
                             lambda err: self.w.menus.message("Could not delete the backup", str(err)), owner=self.w)
        self.w.menus.show("Restore these saves?", f"{b['reason_text']}, {relative_time(b['created'])}: "
                          f"{b['files']} file(s). Your current saves are backed up first.",
                          [("Restore", go, "primary"), ("Delete this backup", delete, "danger"),
                           ("Cancel", self.w.menus.close, "ghost")], focus=0)

    def _collections(self, e) -> None:
        def got(names: list) -> None:
            mine = list(e.collections)
            rows = []
            for n in sorted(set(names) | set(mine), key=str.casefold):
                on = n in mine
                rows.append((("✓  " if on else "     ") + n, lambda n=n, on=on: self._set_collections(
                    e, [x for x in mine if x != n] if on else mine + [n]), "ghost", "In it" if on else ""))
            rows.append(("New collection…", lambda: self._new_collection(e), "primary", ""))
            rows.append(("Close", self.w.menus.close, "ghost", ""))
            self.w.menus.menu(f"Collections — {e.title}", rows, text="A puts the game in or takes it out.")
        self.bridge.call(self.bridge.core.library_call("collections"), got,
                         lambda err: self.w.menus.message("Could not list the collections", str(err)), owner=self.w)

    def _set_collections(self, e, names: list[str]) -> None:
        def done(new) -> None:
            e.organize = new.organize
            self._collections(e)
        self.bridge.call(self.bridge.core.library_call("organize", e.id, collections=names), done,
                         lambda err: self.w.menus.message("Could not change that", str(err)), owner=self.w)

    def _new_collection(self, e) -> None:
        self.w.menus.close()
        self.w.keyboard = Keyboard(self.w, "New collection",
                                   lambda name: self._set_collections(e, e.collections + [name])
                                   if name else None, done_label="Add", limit=40)

    def _rename(self, e) -> None:
        def done(name: str) -> None:
            if name and name != e.title:
                self.bridge.call(self.bridge.core.library_call("update", e.id, title=name),
                                 lambda _r: self.w.toasts.show("Renamed", name, "success"),
                                 lambda err: self.w.menus.message("Could not rename", str(err)), owner=self.w)
        self.w.menus.close()
        self.w.keyboard = Keyboard(self.w, f"Rename {e.title}", done, text=e.title, done_label="Save", symbols=True,
                                   limit=120)

    def _check_update_of(self, e) -> None:
        self.w.menus.busy("Checking for an update…", e.title)

        def show(e2, res: list) -> None:
            rel = e2.release or {}
            err = next((r.get("error") for r in res or [] if r.get("error")), None)
            if rel.get("status") == "update" and rel.get("latest"):
                have = rel.get("version") or "an older version"
                self.w.menus.message("An update is available", f"{e.title}: {rel['latest']} (you have {have}). "
                                     "Manage → Update installs it — saves are backed up first.")
            elif err:
                self.w.menus.message("Could not check", err)
            else:
                self.w.menus.message("No update", f"{e.title} is the newest version the site has.")
        self.bridge.call(self.bridge.core.game_updates.check(e.id, True),
                         lambda res: self.bridge.call(self.bridge.core.library_call("get", e.id),
                                                      lambda e2: show(e2, res), owner=self.w),
                         lambda err: self.w.menus.message("Could not check", str(err)), owner=self.w)

    def _add_to_steam(self, e) -> None:
        def go() -> None:
            self.w.menus.busy("Adding it to Steam…", e.title)
            self.bridge.call(self.bridge.core.library_call("add_to_steam", e.id),
                             lambda _r: self.w.menus.message("Added to Steam",
                                                               f"{e.title} shows up in Steam's library after "
                                                                                 "Steam restarts."),
                             lambda err: self.w.menus.message("Could not add it to Steam", str(err)), owner=self.w)
        self.w.menus.show(f"Add {e.title} to Steam?", "It becomes a non-Steam game in your Steam library, started "
                          "through this app.", [("Add to Steam", go, "primary"), ("Cancel", self.w.menus.close,
                                                                                  "ghost")])

    def _allow_exec(self, e) -> None:
        def go() -> None:
            self.bridge.call(self.bridge.core.library_call("allow_execute", e.id),
                             lambda _r: (self.w.menus.close(), self.w.toasts.show("The file may run now", e.title,
                                                                                  "success")),
                             lambda err: self.w.menus.message("Could not change that", str(err)), owner=self.w)
        self.w.menus.show("Allow this file to run?", f"{Path(e.executable).name} has no permission to run. Only "
                          "allow it for games you trust.", [("Allow", go, "primary"),
                                                            ("Cancel", self.w.menus.close, "ghost")])

    def _remove_keep_files(self, e) -> None:
        def go() -> None:
            self.bridge.call(self.bridge.core.library_call("remove", e.id, False),
                             lambda _r: (self.w.menus.close(), self.w.toasts.show("Removed from the Library",
                                                                                  "Its files are still on disk.")),
                             lambda err: self.w.menus.message("Could not remove it", str(err)), owner=self.w)
        self.w.menus.show(f"Remove {e.title} from the Library?", "Only the Library entry goes — the game's files, "
                          "its prefix and saves stay on disk.", [("Remove", go, "danger"),
                                                                 ("Cancel", self.w.menus.close, "ghost")], focus=1)

    def update_game(self, e) -> None:
        self.w.menus.busy("Opening the update…", e.title)

        def begun(info: dict) -> None:
            def got(game) -> None:
                self.w.menus.close()
                if game is None:
                    self.w.menus.message("Game page not found", "The game's page is not in the catalog any more.")
                    return
                self.w.open_game([game], update=info)
            self.bridge.call(self.bridge.core.game(info["game_id"]), got,
                             lambda err: self.w.menus.message("Could not open the game page", str(err)), owner=self.w)
        self.bridge.call(self.bridge.core.game_updates.begin(e.id), begun,
                         lambda err: self.w.menus.message("Could not update", str(err)), owner=self.w)

    def _cancel_update(self, e) -> None:
        self.bridge.call(self.bridge.core.game_updates.cancel(e.id),
                         lambda _r: (self.w.menus.close(), self.w.toasts.show("Update cancelled", e.title)),
                         lambda err: self.w.menus.message("Could not cancel", str(err)), owner=self.w)

    def _open_entry_page(self, e) -> None:
        def got(game) -> None:
            self.w.menus.close()
            if game is None:
                self.w.menus.message("Game page not found", "The game's page is not in the catalog any more.")
            else:
                self.w.open_game([game])
        self.bridge.call(self.bridge.core.game(e.game_id), got,
                         lambda err: self.w.menus.message("Could not open the game page", str(err)), owner=self.w)

    def uninstall(self, e) -> None:
        if e.id in self.w.running:
            self.w.menus.message("Quit the game first", "A running game cannot be uninstalled.")
            return
        self.w.menus.busy("Checking what belongs to the game…", e.title)

        def got(plan: dict) -> None:
            items = [it for it in plan.get("items") or [] if it.get("default")]
            keys = [it["key"] for it in items]
            lines = [("Removes", it["title"]) for it in items[:8]] or [("Removes", "The library entry")]
            auto = bool(self.actions.settings.get("auto_backup_saves", True))

            def go() -> None:
                self.w.menus.busy(f"Uninstalling {e.title}…", "")
                self.bridge.call(self.bridge.core.uninstall_game(e.id, keys, auto),
                                 lambda _r: (self.w.menus.close(), self.w.toasts.show(
                                       "Uninstalled", e.title + (" — your saves are backed up." if auto else ""),
                                       "success")),
                                 lambda err: self.w.menus.message("Could not uninstall completely", str(err)),
                                 owner=self.w)
            self.w.menus.show(f"Uninstall {e.title}?", ("Your saves are backed up first. " if auto else "")
                              + "Only what the app put there is removed.",
                              [("Uninstall", go, "danger"), ("Cancel", self.w.menus.close, "ghost")], focus=1,
                              lines=lines)
        self.bridge.call(self.bridge.core.uninstall_plan(e.id), got,
                         lambda err: self.w.menus.message("Could not uninstall", str(err)), owner=self.w)
