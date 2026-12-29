"""The Settings tab."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from PySide6.QtCore import QRectF
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QApplication

from ezgd.core.fsutil import format_bytes, free_space
from ezgd.ui.couch.keyboard import Keyboard
from ezgd.ui.couch.page import Item, Page
from ezgd.ui.couch.placing import on_wayland
from ezgd.ui.couch.settings_topics import (ADVANCED, ADVANCED_TOPICS, EVERYDAY_TOPICS, GAME_UPDATES, NOTES, Topic,
                                           VOLUMES, game_updates, switches)
from ezgd.ui.widgets.setting_rows import speed_text, SPEEDS


def _mount_points() -> list[Path]:
    user = os.environ.get("USER") or ""
    out = []
    for base in (Path("/run/media") / user, Path("/media") / user, Path("/mnt"), Path("/media")):
        try:
            for p in sorted(base.iterdir()):
                if p.is_dir() and os.path.ismount(p) and os.access(p, os.W_OK):
                    out.append(p)
        except OSError:
            continue
    seen: set[str] = set()
    return [p for p in out if not (str(p) in seen or seen.add(str(p)))]


TOPIC_HIT = 1000                       # a mouse click on a topic: TOPIC_HIT + its place in the list


class SettingsPage(Page):
    """Topics on the left, the picked one's settings on the right. "Advanced settings", the last topic, lists the rest:
    opening one of those puts the advanced topics on the left (B: back)."""

    def __init__(self, w):
        super().__init__(w)
        self.side = "topics"                         # where the selector is: topics | rows
        self.advanced = False                        # the everyday topics, or the advanced ones
        self.topic = 0
        self.items: list[Item] = []                  # the picked topic's settings …
        self.focus = 0                               # … and the picked one of them
        self.app: dict = {}

    @property
    def topics(self) -> list[Topic]:
        return ADVANCED_TOPICS if self.advanced else EVERYDAY_TOPICS

    def activate(self) -> None:
        b = self.w.bridge
        b.call(b.core.app_updates.status(), self._app_status, lambda _e: None, owner=self.w)
        self.show(False)

    def _app_status(self, st: dict) -> None:
        self.app = st
        self._build()
        self.w.update()

    def _get(self, key: str):
        return self.w.actions.settings.get(key)

    def _set(self, key: str, value) -> None:
        if key == "own_overlay" and value:
            self._own_overlay_on()
            return
        before = self.w.actions.settings.get(key)
        self.w.actions.settings[key] = value
        b = self.w.bridge

        def refused(e) -> None:                      # not taken: show what is really set
            self.w.actions.settings[key] = before
            self.w.actions.fail("Settings", e)
            self._build()
        b.call(b.core.set_setting(key, value), lambda _v: None, refused, owner=self.w)
        if key == "reduce_motion":
            self.w.reduce_motion = bool(value)
        self._build()

    def _own_overlay_on(self) -> None:
        """Our overlay, switched on here: the first time, two lines on what it does, then the Steam client bridge is
        set up (Steam restarts once)."""
        w, b = self.w, self.w.bridge

        def turned_on(st: dict) -> None:
            w.menus.close()
            if not st.get("ready"):
                w.menus.message("Our overlay", "Steam did not come back with it — start Steam and try again.")
                return
            w.actions.settings["own_overlay"] = True
            b.call(b.core.set_setting("own_overlay", True), lambda _v: None, lambda e: w.actions.fail("Settings", e),
                   owner=w)
            w.toasts.show("Our overlay is on", "Chats and invites are in the quick menu.", "success")
            self._build()

        def go() -> None:
            w.menus.busy("Setting up our overlay…", "Steam restarts once.")
            b.call(b.core.friends.bridge_setup(), turned_on,
                   lambda e: (w.menus.close(), w.menus.message("Our overlay could not be switched on", str(e))),
                   owner=w)

        def checked(st: dict) -> None:
            if st.get("set_up") and st.get("ready"):
                turned_on(st)
                return
            from ezgd.platform.steambridge import FIRST_TIME
            w.menus.show("Our overlay", "\n".join(FIRST_TIME), [("Turn on", go, "primary"),
                                                                ("Cancel", w.menus.close, "ghost")])
        b.call(b.core.friends.bridge_status(), checked, lambda e: w.menus.message("Our overlay", str(e)), owner=w)

    def _build(self) -> None:
        items: list[Item] = []
        st, topic = self.w.actions.settings, self.topics[self.topic]
        before, after = {"downloads": (self._download_rows, None), "games": (self._game_rows, None),
                         "app": (self._size_row, self._app_rows), "advanced": (self._advanced_list, None),
                         "display": (self._display_rows, None), "storage": (self._storage_rows, None),
                         "more_downloads": (self._more_download_rows, None),
                         "start": (None, self._about_row)}.get(topic.key, (None, None))
        if before is not None:
            before(items, st)
        self._switches(items, st, topic)
        if after is not None:
            after(items, st)
        old = self.items[self.focus].label if 0 <= self.focus < len(self.items) else None
        self.items = items
        same = next((k for k, it in enumerate(items) if it.label == old), None)
        self.focus = same if same is not None else self._first(items)

    def open_topic(self, k: int, side: str = "topics") -> None:
        self.topic, self.side = k, side
        self.items, self.focus = [], 0
        self._ss = self._ss_t = 0.0
        self._build()
        self.w.update()

    def show(self, advanced: bool, topic: int = 0, side: str = "topics") -> None:
        """The everyday topics, or the advanced ones."""
        self.advanced = advanced
        self._ts = self._ts_t = 0.0
        self.open_topic(topic, side)

    def _advanced_list(self, items: list, st: dict) -> None:
        for k, t in enumerate(ADVANCED_TOPICS):
            items.append(Item(t.title, lambda k=k: self.show(True, k, "rows"), t.note, value="›"))

    def _game_rows(self, items: list, st: dict) -> None:
        items.append(Item("When a game has an update", lambda: self._cycle_updates(1), "", "choice",
                          dict(GAME_UPDATES)[game_updates(st)], left=lambda: self._cycle_updates(-1),
                          right=lambda: self._cycle_updates(1)))

    def _more_download_rows(self, items: list, st: dict) -> None:
        if not st.get("downloads_in_game_folder", True):
            items.append(Item("Downloads folder", lambda: self._choose_folder("download_dir"), "", "row",
                              str(st.get("download_dir") or "")))
        items.append(Item("Pause all downloads", self._pause_all))
        items.append(Item("Resume all downloads", self._resume_all))

    def _storage_rows(self, items: list, st: dict) -> None:
        items.append(Item("Storage", self._storage, "Free space, and how much each game takes"))
        items.append(Item("Clean up leftovers", self._cleanup, "Archives of installed games, unused prefixes, "
                          "half-finished folders"))
        items.append(Item("Import a game", self._import, "A game folder that is already in your games folder"))
        items.append(Item("Check every game for updates", self._check_game_updates, "Reads each game's page again"))

    def _download_rows(self, items: list, st: dict) -> None:
        items.append(Item("Games folder", lambda: self._choose_folder("install_dir"),
                          "Where new games go. Games you already have stay where they are.", "row",
                          str(st.get("install_dir") or "")))
        n = int(st.get("max_concurrent_downloads") or 3)
        items.append(Item("Downloads at the same time", lambda: self._cycle_num(1), "", "choice", str(n),
                          left=lambda: self._cycle_num(-1), right=lambda: self._cycle_num(1)))
        sp = int(st.get("http_speed_limit_kbps") or 0)
        items.append(Item("Download speed limit", lambda: self._cycle_speed(1), "", "choice", speed_text(sp),
                          left=lambda: self._cycle_speed(-1), right=lambda: self._cycle_speed(1)))

    def _switches(self, items: list, st: dict, topic: Topic) -> None:
        for key, text in switches(topic):
            items.append(Item(text, lambda k=key: self._set(k, not bool(self._get(k))), NOTES.get(key, ""), "toggle",
                              "on" if st.get(key) else "off"))
            if key in VOLUMES and st.get(key):
                vk, vt, vd = VOLUMES[key]
                items.append(Item(vt, lambda k=vk: self._step_volume(k, 5), "", "choice", f"{int(st.get(vk, vd))} %",
                                  left=lambda k=vk: self._step_volume(k, -5),
                                  right=lambda k=vk: self._step_volume(k, 5)))

    def _app_rows(self, items: list, st: dict) -> None:
        from ezgd import __version__
        latest = self.app.get("latest") or {}
        if self.app.get("staged") and self.app.get("can_install"):
            items.append(Item("Restart and install the update", self._install_update,
                              f"Version {latest.get('version') or ''} is downloaded and checked", "primary"))
        elif latest.get("newer") and self.app.get("can_install"):
            items.append(Item(f"Download version {latest['version']}", self._download_update,
                              f"You have {__version__}", "primary"))
        else:
            src = " (runs from source code)" if self.app and not self.app.get("packaged") else ""
            items.append(Item("Check for an app update", self._check_update, f"You have version {__version__}{src}"))

    def _about_row(self, items: list, st: dict) -> None:
        from ezgd import __version__
        items.append(Item(f"EZ Game Downloader {__version__}", kind="info",
                          note="Respect copyright and the terms of the sites you use."))

    def _cycle_updates(self, d: int) -> None:
        keys = [k for k, _t in GAME_UPDATES]
        cur = game_updates(self.w.actions.settings)
        new = keys[(keys.index(cur) + d) % len(keys)]
        self._set("auto_update_games", new == "auto")
        self._set("check_game_updates", new != "off")

    # ------------------------------------------------------------ display
    def _screens(self) -> list[tuple[str, str]]:
        from PySide6.QtWidgets import QApplication
        from ezgd.ui.window_control import real_size
        out = [("", "The app's screen")]
        for sc in QApplication.screens():
            pw, ph = real_size(sc)
            out.append((sc.name(), f"{sc.name()} · {pw}×{ph}"))
        return out

    def _resolutions(self) -> list[tuple[str, str]]:
        from ezgd.ui.window_control import real_size
        screen, _geo, _mode = self.w.placing.display_target()
        own = "%dx%d" % real_size(screen)
        common = ["1280x720", "1600x900", "1920x1080", "2560x1080", "2560x1440", "3440x1440", "3840x1600",
                  "3840x2160", "5120x1440"]
        vals = [own] + [c for c in common if c != own]
        cur = str(self._get("couch_resolution") or "")
        if cur and cur not in vals:
            vals.insert(1, cur)
        return [(v, v.replace("x", " × ") + ("  (this screen)" if v == own else "")) for v in vals]

    def _display_rows(self, items: list, st: dict) -> None:
        screens = self._screens()
        cur = str(st.get("couch_screen") or "")
        label = next((t for v, t in screens if v == cur), screens[0][1])
        items.append(Item("Screen", lambda: self._cycle_display("couch_screen", screens, 1), "", "choice", label,
                          left=lambda: self._cycle_display("couch_screen", screens, -1),
                          right=lambda: self._cycle_display("couch_screen", screens, 1)))
        modes = [("fullscreen", "Full screen"), ("borderless", "Borderless window"), ("custom", "Custom size")]
        mode = str(st.get("couch_window") or "fullscreen")
        # (on Wayland a borderless window is full screen — the same picture — so only a custom size is a different
        # try; a friend's KDE kept a full-screen couch mode small while a custom size filled it every time)
        tip = ("Try “Custom size” at your screen's resolution if couch mode does not fill your screen"
               if on_wayland() else "Try “Borderless window” or a custom size if couch mode does not fill your screen")
        items.append(Item("Window", lambda: self._cycle_display("couch_window", modes, 1), tip,
                          "choice", dict(modes).get(mode, "Full screen"),
                          left=lambda: self._cycle_display("couch_window", modes, -1),
                          right=lambda: self._cycle_display("couch_window", modes, 1)))
        if mode == "custom":
            res = self._resolutions()
            if not st.get("couch_resolution"):
                st["couch_resolution"] = res[0][0]
            cur_res = str(st.get("couch_resolution"))
            items.append(Item("Resolution", lambda: self._cycle_display("couch_resolution", res, 1), "", "choice",
                              dict(res).get(cur_res, cur_res),
                              left=lambda: self._cycle_display("couch_resolution", res, -1),
                              right=lambda: self._cycle_display("couch_resolution", res, 1)))
        on = bool(st.get("couch_steady_frames", True))
        items.append(Item("Steady frame rate (no flicker on VRR / FreeSync / G-Sync screens)",
                          lambda: (self._set("couch_steady_frames", not bool(self._get("couch_steady_frames"))),
                                   self.w.frames.set_pace(self.w.screen())), "", "toggle", "on" if on else "off"))

    def _size_row(self, items: list, st: dict) -> None:
        sizes = [75, 90, 100, 110, 125, 150, 175, 200]
        size = int(st.get("couch_ui_scale") or 100)
        items.append(Item("Interface size", lambda: self._cycle_scale(sizes, 1), "", "choice", f"{size} %",
                          left=lambda: self._cycle_scale(sizes, -1), right=lambda: self._cycle_scale(sizes, 1)))

    def _cycle_display(self, key: str, options: list[tuple[str, str]], d: int) -> None:
        values = [v for v, _t in options]
        cur = str(self._get(key) or values[0])
        i = values.index(cur) if cur in values else 0
        new = values[(i + d) % len(values)]
        if new == cur:
            return
        before = {k: self._get(k) for k in ("couch_screen", "couch_window", "couch_resolution")}
        self._set(key, new)
        self.w.placing.apply(revert=before)           # asks "Keep these display settings?" (back in 15 s)

    def _step_volume(self, key: str, d: int) -> None:
        cur = int(self._get(key) or 0)
        new = max(0, min(100, (cur + d) // 5 * 5 if d > 0 else -((-(cur + d)) // 5) * 5))
        if new == cur:
            return
        self._set(key, new)
        if key == "couch_sounds_volume":
            self.w.sounds.play("select", new / 100)        # how it sounds now

    def _cycle_scale(self, sizes: list[int], d: int) -> None:
        cur = int(self._get("couch_ui_scale") or 100)
        i = min(range(len(sizes)), key=lambda k: abs(sizes[k] - cur))
        self._set("couch_ui_scale", sizes[max(0, min(len(sizes) - 1, i + d))])
        self.w._fonts.clear()
        self.w.top_bar.tab_fit.clear()
        self.w.images.clear()
        self.w.update()

    def _cycle_num(self, d: int) -> None:
        n = int(self._get("max_concurrent_downloads") or 3) + d
        self._set("max_concurrent_downloads", max(1, min(16, n)))

    def _cycle_speed(self, d: int) -> None:
        cur = int(self._get("http_speed_limit_kbps") or 0)
        i = min(range(len(SPEEDS)), key=lambda k: abs(SPEEDS[k] - cur))
        v = SPEEDS[(i + d) % len(SPEEDS)]
        self._set("http_speed_limit_kbps", v)
        self._set("torrent_download_limit_kbps", v)

    def _choose_folder(self, key: str) -> None:
        cur = Path(str(self._get(key) or Path.home()))
        name = "Games" if key == "install_dir" else "EZ Games"
        options = [cur, Path.home() / "Games" if key == "install_dir" else Path.home() / "Downloads" / "EZ Games"]
        options += [m / name for m in _mount_points()]
        seen: set[str] = set()
        rows = []
        for o in options:
            if str(o) in seen:
                continue
            seen.add(str(o))
            try:
                free = format_bytes(free_space(o)) + " free"
            except OSError:
                free = ""
            rows.append((str(o) + ("   ✓" if o == cur else ""), lambda o=o: self._pick(key, o), "ghost", free))
        rows.append(("Close", self.w.menus.close, "ghost", ""))
        self.w.menus.menu("Games folder" if key == "install_dir" else "Downloads folder", rows,
                          text="Where new games go. Games you already have stay where they are. Other drives show "
                          "up here when they are mounted.")

    def _pick(self, key: str, path: Path) -> None:
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.w.menus.message("Cannot use this folder", str(exc))
            return
        self.w.menus.close()
        self._set(key, str(path))
        self.w.toasts.show("Folder changed", str(path), "success")

    # ------------------------------------------------------------ library
    def _check_game_updates(self) -> None:
        w = self.w
        w.menus.busy("Checking every game for updates…", "Each game's page is read again — this can take a minute.")

        def done(res: list) -> None:
            def show(entries) -> None:
                ups = [e for e in entries if (e.release or {}).get("status") == "update"]
                w.set_entries(entries)
                if ups:
                    rows = [(f"{e.title}  →  {e.release.get('latest')}", lambda e=e: w.game_menu.update_game(e),
                             "primary",
                             f"You have {e.release.get('version') or 'an older version'}") for e in ups]
                    rows.append(("Close", w.menus.close, "ghost", ""))
                    w.menus.menu("Updates are available", rows,
                                 text="A downloads the update; saves are backed up first.")
                else:
                    errs = [r for r in res or [] if r.get("error")]
                    w.menus.message("Everything is up to date", f"{len(errs)} site(s) did not answer." if errs else "")
            w.bridge.call(w.bridge.core.library_entries(), show, owner=w)
        w.bridge.call(w.bridge.core.game_updates.check(None, True), done,
                      lambda err: w.menus.message("Could not check", str(err)), owner=w)

    def _storage(self) -> None:
        w = self.w
        w.menus.busy("Measuring…", "Every game's files, prefix and saves.")

        def got(r: dict) -> None:
            rows = []
            for d in r.get("disks") or []:
                rows.append((f"{d['label']}: {format_bytes(d['free'])} free of {format_bytes(d['total'])}", None,
                             "ghost", d["path"]))
            byid = {e.id: e for e in w.entries}
            for g in (r.get("games") or [])[:30]:
                e = byid.get(g["entry_id"])
                parts = [f"game {format_bytes(g['files'])}"] + ([f"downloads {format_bytes(g['downloads'])}"]
                                                                if g["downloads"] else []) + \
                    ([f"prefix {format_bytes(g['prefix'])}"] if g["prefix"] else [])
                rows.append((f"{g['title']} — {format_bytes(g['total'])}",
                             (lambda e=e: w.game_menu.open(e)) if e is not None else None, "ghost", " · ".join(parts)))
            rows.append(("Clean up leftovers", self._cleanup, "primary", ""))
            rows.append(("Close", w.menus.close, "ghost", ""))
            rows = [(t, fn or (lambda: None), k, n) for t, fn, k, n in rows]
            w.menus.menu("Storage", rows, text="A on a game opens Manage (uninstall, saves, …).")
        w.bridge.call(w.bridge.core.storage_report(), got, lambda err: w.menus.message("Could not measure", str(err)),
                      owner=w)

    def _cleanup(self) -> None:
        w = self.w
        w.menus.busy("Looking for leftovers…")

        def got_left(left: list) -> None:
            def got_arch(arch: dict) -> None:
                size = sum(x.get("size", 0) for x in left) + (arch.get("size") or 0)
                if not left and not arch.get("items"):
                    w.menus.message("Nothing to clean up",
                                    "No leftovers, unused prefixes or archives of installed games.")
                    return
                lines = [("Leftovers", f"{len(left)} — {format_bytes(sum(x.get('size', 0) for x in left))}"),
                         ("Archives", f"{len(arch.get('items') or [])} of installed games — "
                          f"{format_bytes(arch.get('size') or 0)}")]

                def go() -> None:
                    w.menus.busy("Cleaning up…")

                    def after_left(_r) -> None:
                        w.bridge.call(w.bridge.core.delete_leftover_archives(),
                                      lambda _a: (w.menus.close(), w.toasts.show(
                                          "Cleaned up", f"{format_bytes(size)} freed.", "success")),
                                      lambda err: w.menus.message("Could not clean up everything", str(err)), owner=w)
                    w.bridge.call(w.bridge.core.delete_leftovers([x["path"] for x in left]), after_left,
                                  lambda err: w.menus.message("Could not clean up everything", str(err)), owner=w)
                w.menus.show(f"Free {format_bytes(size)}?", "Only things nothing uses any more: archives of games "
                             "that are installed, folders of unfinished installs, prefixes of removed games.",
                             [("Clean up", go, "danger"), ("Cancel", w.menus.close, "ghost")], lines=lines,
                             focus=1)
            w.bridge.call(w.bridge.core.leftover_archives(), got_arch, owner=w)
        w.bridge.call(w.bridge.core.find_leftovers(), got_left,
                      lambda err: w.menus.message("Could not look for leftovers", str(err)), owner=w)

    def _import(self) -> None:
        w = self.w
        root = Path(str(self._get("install_dir") or Path.home() / "Games"))
        known = {str(Path(e.install_path)) for e in w.entries if e.install_path}
        try:
            folders = sorted((d for d in root.iterdir() if d.is_dir() and not d.name.startswith(".")
                              and str(d) not in known), key=lambda d: d.name.casefold())
        except OSError:
            folders = []
        if not folders:
            w.menus.message("No new game folders", f"Every folder in {root} is already in your Library. Copy a game's "
                                                   "folder there, then import it here.")
            return

        def pick(d: Path) -> None:
            def done(title: str) -> None:
                if not title:
                    return
                w.bridge.call(w.bridge.core.library_call("import_folder", title, str(d)),
                              lambda e: (w.toasts.show("Imported", title, "success"), w.open_setup(e)),
                              lambda err: w.menus.message("Could not import it", str(err)), owner=w)
            w.menus.close()
            w.keyboard = Keyboard(w, "The game's name", done, text=d.name, done_label="Import", symbols=True,
                                  limit=120)
        rows = [(d.name, lambda d=d: pick(d), "ghost", str(d)) for d in folders[:40]]
        rows.append(("Close", w.menus.close, "ghost", ""))
        w.menus.menu("Import a game", rows, text=f"Game folders in {root} that are not in your Library yet.")

    def _pause_all(self) -> None:
        b = self.w.bridge
        b.call(b.core.pause_all(), lambda _r: self.w.toasts.show("All downloads paused"), owner=self.w)

    def _resume_all(self) -> None:
        b = self.w.bridge
        b.call(b.core.resume_all(), lambda _r: self.w.toasts.show("Downloads resumed", kind="success"), owner=self.w)

    def _check_update(self) -> None:
        b = self.w.bridge
        self.w.menus.busy("Looking for a new version…", "")

        def done(info: dict) -> None:
            self.w.menus.close()
            if info.get("newer"):
                self.w.toasts.show("App update available", f"Version {info['version']}", "success")
            else:
                self.w.toasts.show("You have the newest version", info.get("current") or "")
            b.call(b.core.app_updates.status(), self._app_status, lambda _e: None, owner=self.w)
        b.call(b.core.app_updates.check(True), done,
               lambda e: self.w.menus.message("Could not check for an update", str(e)),
               owner=self.w)

    def _download_update(self) -> None:
        b = self.w.bridge
        self.w.menus.busy("Downloading the update…", "It is checked against its published SHA-256 before anything is "
                                                     "installed.")

        def done(_r) -> None:
            self.w.menus.close()
            b.call(b.core.app_updates.status(), self._app_status, lambda _e: None, owner=self.w)
        b.call(b.core.app_updates.download(), done,
               lambda e: self.w.menus.message("Could not download the update", str(e)),
               owner=self.w)

    def _install_update(self) -> None:
        def go() -> None:
            b = self.w.bridge
            self.w.menus.busy("Restarting…", "The app closes, swaps in the new version and starts again.")

            def done(_r) -> None:
                win = self.w.actions.parent()
                if hasattr(win, "force_quit"):
                    win.force_quit()
            b.call(b.core.app_updates.install(sys.argv[1:]), done,
                   lambda e: self.w.menus.message("Could not install the update", str(e)), owner=self.w)
        self.w.menus.show("Restart and update?", "The app closes, swaps in the new version and starts again. "
                          "Downloads pause and continue after the restart. Games keep running.",
                          [("Restart and update", go, "primary"), ("Cancel", self.w.menus.close, "ghost")])

    def command(self, name: str) -> str | None:
        if self.side == "topics":
            if name in ("a", "right"):
                self.side = "rows"
            elif name == "b" and self.advanced:      # back where they were opened
                self.show(False, next(k for k, t in enumerate(EVERYDAY_TOPICS) if t.key == ADVANCED))
            elif name != "left":
                k = self.topic
                answer = self._list_command(self._topic_items(), "topic", name)
                if self.topic != k:
                    self.open_topic(self.topic)
                return answer
            return None
        if name == "b" or name == "left" and self.items[self.focus].left is None:
            self.side = "topics"
            return None
        return self._list_command(self.items, "focus", name)

    def hit(self, idx: int, click: bool) -> None:
        if 0 <= idx - TOPIC_HIT < len(self.topics):
            self.open_topic(idx - TOPIC_HIT)
        elif 0 <= idx < len(self.items) and self.items[idx].focusable:
            self.side, self.focus = "rows", idx
            if click and self.items[idx].action:
                self.items[idx].action()

    def hints(self) -> list[tuple[str, str]]:
        it = self.items[self.focus] if self.side == "rows" and 0 <= self.focus < len(self.items) else None
        if it is not None and it.kind == "choice":
            return [("lr", "Change"), ("b", "Back")]
        if it is not None and it.kind == "toggle":
            return [("a", "Switch on/off"), ("b", "Back")]
        return [("a", "Select" if it is not None else "Open"), ("b", "Back")]

    def _topic_items(self) -> list[Item]:
        return [Item(t.title, kind="topic", value="picked" if k == self.topic else "")
                for k, t in enumerate(self.topics)]

    def paint(self, p: QPainter) -> None:
        w = self.w
        s, W, H = self.s, w.width(), w.height()
        if not self.items:
            self._build()
        y = self._heading(p, "Advanced settings" if self.advanced else "Settings", "Changes apply right away") + 6 * s
        left, h = 72 * s, H - 76 * s - 24 * s - y
        side_w = min(380 * s, W * 0.26)
        rows_x = left + side_w + 52 * s
        live = w.zone == "main" and w.overlay is None and w.keyboard is None
        self._list(p, self._topic_items(), self.topic, QRectF(left, y, side_w, h), "_ts",
                   focused=live and self.side == "topics", hit=TOPIC_HIT)
        self._list(p, self.items, self.focus, QRectF(rows_x, y, W - left - rows_x, h), "_ss",
                   focused=live and self.side == "rows")
