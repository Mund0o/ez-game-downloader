"""One game's settings: Proton, limits, fixes."""

from __future__ import annotations

from PySide6.QtCore import QRectF, QTimer
from PySide6.QtGui import QPainter

from ezgd.ui.couch.keyboard import Keyboard
from ezgd.ui.couch.page import Item, Page
FPS_LIMITS = [0, 30, 40, 45, 60, 72, 90, 120, 144, 165, 240]
RUN_WITH = [("auto", "Automatic"), ("proton", "Proton"), ("wine", "Wine"), ("native", "Native (no Proton)"),
            ("steam", "Steam shortcut")]
SHOWN_FIXES = {"mangohud", "gamemode", "no_steam_overlay"}         # (their own rows above)
FIX_ORDER = ["Recommended", "Graphics", "Audio", "Stability", "Performance & overlays", "Compatibility",
             "Troubleshooting"]


class GameSettingsPage(Page):
    """One game's start settings from the couch: Proton version, FPS limit, MangoHud, GameMode, the Steam overlay
    and launch options. The same settings as the desktop's Properties / Fixes; they apply at the next start."""

    def __init__(self, w, entry, back_to_game: bool = False):
        super().__init__(w)
        self.e = entry
        self.back_to_game = back_to_game         # opened from the quick menu: B goes back into the game
        self.focus = 0
        self.items: list[Item] = []
        self.fixes: dict[str, dict] = {}         # fix key → its state (enabled, installed)
        self.protons: list[str] = []
        self.loaded = False

    # ------------------------------------------------------------ data
    def activate(self) -> None:
        b = self.w.bridge
        b.call(b.core.library_call("fixes_for", self.e.id), self._got_fixes, lambda _err: self._got_fixes([]),
               owner=self.w)
        b.call(b.core.library_call("protons"), self._got_protons, lambda _err: self._got_protons([]), owner=self.w)
        self._build()

    def _got_fixes(self, states: list) -> None:
        self.fixes = {st["key"]: st for st in states or []}
        self.loaded = True
        self._build()
        self.w.update()

    def _got_protons(self, protons: list) -> None:
        self.protons = [p.name for p in protons or []]
        self._build()
        self.w.update()

    def _saved(self, e) -> None:
        if e is not None:
            self.e = e
        self._build()
        self.w.update()

    def _failed(self, err) -> None:
        self.w.toasts.show("Could not save", str(err), "error")
        self._build()
        self.w.update()

    def _update(self, **changes) -> None:
        b = self.w.bridge
        b.call(b.core.library_call("update", self.e.id, **changes), self._saved, self._failed, owner=self.w)

    # ------------------------------------------------------------ rows
    def _build(self) -> None:
        e, items = self.e, []
        cfg = e.compat_config
        windows = "opt:wined3d" in self.fixes or "runtime" in self.fixes      # a Proton game (Fixes says so)
        if e.id in self.w.running:
            items.append(Item("▶  Back to the game", self._to_game, "Changes here apply from its next start",
                              "primary"))
        items.append(Item("Starts with", kind="header"))
        if windows or e.proton_version:
            names = [""] + self.protons
            cur = e.proton_version or ""
            label = cur or "Automatic (the app's choice)"
            items.append(Item("Proton version", lambda: self._cycle_proton(names, 1),
                              "Which Proton runs the game; Automatic follows Settings", "choice", label,
                              left=lambda: self._cycle_proton(names, -1), right=lambda: self._cycle_proton(names, 1)))
        if "no_steam_overlay" in self.fixes:
            on = not self.fixes["no_steam_overlay"].get("enabled")
            items.append(Item("Steam overlay", lambda: self._toggle_fix("no_steam_overlay"),
                              "Steam's FPS counter, pop-ups, friends and chat in the game while Steam runs", "toggle",
                              "on" if on else "off"))
        method = str(e.launch_method)
        items.append(Item("Run with", lambda: self._cycle_method(1), "Automatic: Proton for Windows games",
                          "choice", dict(RUN_WITH).get(method, method),
                          left=lambda: self._cycle_method(-1), right=lambda: self._cycle_method(1)))
        args = e.launch_args or ""
        items.append(Item("Launch options", self._edit_args, args or "None — e.g.  -dx11   or   MANGOHUD=1 %command%",
                          "row", "Edit"))
        items.append(Item("Steam App ID", self._edit_app_id, "Steam's number for the game: artwork, protonfixes, "
                          "ratings", "row", str(e.steam_app_id or "None")))
        if windows:
            items.append(Item("DLL overrides (advanced)", self._edit_dlls, cfg.dll_overrides or "None — e.g. "
                              "winmm=n,b;version=n,b", "row", "Edit"))
        items.append(Item("Performance", kind="header"))
        fps = cfg.fps_limit
        items.append(Item("FPS limit", lambda: self._cycle_fps(1),
                          "Caps DirectX games (most Windows games) — smoother and cooler on a fast PC", "choice",
                          f"{fps} FPS" if fps else "No limit",
                          left=lambda: self._cycle_fps(-1), right=lambda: self._cycle_fps(1)))
        for key, label, note in (("mangohud", "MangoHud", "FPS, frame times and temperatures on screen"),
                                 ("gamemode", "GameMode", "Asks the system for full CPU / GPU speed while it runs")):
            st = self.fixes.get(key)
            if st is None:
                continue
            if not st.get("available", True):
                items.append(Item(label, None, st.get("unavailable_reason") or "Not installed", "info"))
                continue
            items.append(Item(label, lambda k=key: self._toggle_fix(k), note, "toggle",
                              "on" if st.get("enabled") else "off"))
        rest = [st for k, st in self.fixes.items() if k not in SHOWN_FIXES]
        rest.sort(key=lambda st: (FIX_ORDER.index(st.get("category")) if st.get("category") in FIX_ORDER else 99,
                                  st.get("title", "")))
        cat = None
        for st in rest:
            if st.get("category") != cat:
                cat = st.get("category")
                items.append(Item(f"Fixes — {cat}", kind="header"))
            note = st.get("recommended") or st.get("description") or ""
            if not st.get("available", True):
                items.append(Item(st["title"], None, st.get("unavailable_reason") or note, "info"))
                continue
            items.append(Item(st["title"], lambda k=st["key"]: self._toggle_fix(k), note, "toggle",
                              "on" if st.get("enabled") else "off"))
        if windows:
            items.append(Item("Proton prefix", kind="header"))
            items.append(Item("winecfg", lambda: self._tool("winecfg"), "Wine's own settings — opens a window "
                              "(use the mouse); couch mode comes back when it closes"))
            items.append(Item("Winetricks", lambda: self._tool("winetricks"), "Install Windows parts into the "
                              "game's prefix — opens a window"))
            items.append(Item("Reset the prefix…", self._reset_prefix, "A fresh Windows folder for the game; saves "
                              "are backed up first", "danger"))
        items.append(Item("Help", kind="header"))
        items.append(Item("Fix problems", lambda: self.w.repairing.fix_game(self.e),
                          "Finds out why it does not start and repairs it (may test-start the game)"))
        items.append(Item("See what's wrong", lambda: self.w.repairing.diagnose_list(self.e),
                          "Every finding of the debugging assistant, each with its fix"))
        running = self.e.id in self.w.running
        items.append(Item("Running now — changes apply the next time it starts" if running else
                          "Changes apply the next time the game starts", kind="info"))
        old = self.items[self.focus].label if 0 <= self.focus < len(self.items) else None
        self.items = items
        same = next((k for k, it in enumerate(items) if it.label == old), None)
        self.focus = same if same is not None and items[same].focusable else self._first(items)

    def _cycle_proton(self, names: list[str], d: int) -> None:
        if len(names) < 2:
            return
        cur = self.e.proton_version or ""
        i = names.index(cur) if cur in names else 0
        new = names[(i + d) % len(names)]
        self.e.proton_version = new or None
        self._build()
        self._update(proton_version=new or None)

    def _cycle_fps(self, d: int) -> None:
        cfg = self.e.compat_config
        i = FPS_LIMITS.index(cfg.fps_limit) if cfg.fps_limit in FPS_LIMITS else 0
        cfg.fps_limit = FPS_LIMITS[(i + d) % len(FPS_LIMITS)]
        self.e.compat = cfg.to_dict()
        self._build()
        self._update(compat=cfg.to_dict())

    def _toggle_fix(self, key: str) -> None:
        st = self.fixes.get(key)
        if st is None:
            return
        if key == "mangohud":                                # on / off over the running game too
            st["enabled"] = not st.get("enabled")
            self._build()
            b = self.w.bridge
            b.call(b.core.library_call("set_mangohud", self.e.id, bool(st["enabled"])),
                   lambda _r: b.call(b.core.library_call("get", self.e.id), self._saved, owner=self.w),
                   self._failed, owner=self.w)
            return
        st["enabled"] = not st.get("enabled")
        if st["enabled"] and st.get("group"):                # only one of a group (e.g. Godot's renderer)
            for k, other in self.fixes.items():
                if k != key and other.get("group") == st["group"]:
                    other["enabled"] = False
        enabled = sorted(k for k, v in self.fixes.items() if v.get("enabled"))
        self._build()
        b = self.w.bridge
        b.call(b.core.library_call("set_fixes", self.e.id, enabled), self._saved, self._failed, owner=self.w)

    def _cycle_method(self, d: int) -> None:
        values = [v for v, _t in RUN_WITH]
        cur = str(self.e.launch_method)
        new = values[(values.index(cur) + d) % len(values)] if cur in values else values[0]
        self._update(launch_method=new)

    def _edit_app_id(self) -> None:
        def done(text: str) -> None:
            digits = "".join(ch for ch in text if ch.isdigit())
            self._update(steam_app_id=int(digits) if digits else None)
        self.w.keyboard = Keyboard(self.w, f"Steam App ID — {self.e.title}", done,
                                   text=str(self.e.steam_app_id or ""), done_label="Save", limit=12)

    def _edit_dlls(self) -> None:
        def done(text: str) -> None:
            cfg = self.e.compat_config
            cfg.dll_overrides = text.strip()
            self._update(compat=cfg.to_dict())
        self.w.keyboard = Keyboard(self.w, f"DLL overrides — {self.e.title}", done,
                                   text=self.e.compat_config.dll_overrides, done_label="Save", symbols=True, limit=240)

    def _tool(self, tool: str) -> None:
        """winecfg / Winetricks: their window needs the screen (couch mode steps aside until it has closed)."""
        w, e = self.w, self.e

        def started(_r) -> None:
            w.toasts.show(f"{tool} is open", "Couch mode comes back when you close it.")
            w.in_front.step_away("tool")
            QTimer.singleShot(4000, w, lambda: self._watch_tool(0))
        w.bridge.call(w.bridge.core.library_call("prefix_tool", e.id, tool), started,
                      lambda err: w.menus.message(f"Could not open {tool}", str(err)), owner=w)

    def _watch_tool(self, n: int) -> None:
        w = self.w

        def got(pids: list) -> None:
            if pids and n < 900:                             # (gives up after an hour)
                QTimer.singleShot(2000, w, lambda: self._watch_tool(n + 1))
            else:
                w.in_front.come_back_from("tool")
                self.activate()
        w.bridge.call(w.bridge.core.library_call("game_processes", self.e.id), got,
                      lambda _err: w.in_front.come_back_from("tool"), owner=w)

    def _reset_prefix(self) -> None:
        w, e = self.w, self.e

        def go() -> None:
            w.menus.busy("Resetting the prefix…", e.title)
            w.bridge.call(w.bridge.core.library_call("reset_prefix", e.id),
                          lambda _r: (w.menus.close(), w.toasts.show("Prefix reset", "It is made fresh at the "
                                                                     "next start.", "success")),
                          lambda err: w.menus.message("Could not reset the prefix", str(err)), owner=w)
        if e.id in w.running:
            w.menus.message("Quit the game first", "The prefix is in use while the game runs.")
            return
        w.menus.show("Reset the Proton prefix?", "The game's Windows folder is deleted and made fresh at the next "
                     "start. Your saves are backed up first; installed extras (winetricks) are gone.",
                     [("Reset", go, "danger"), ("Cancel", w.menus.close, "ghost")], focus=1)

    def _edit_args(self) -> None:
        def done(text: str) -> None:
            self._update(launch_args=text)
        self.w.keyboard = Keyboard(self.w, f"Launch options — {self.e.title}", done, text=self.e.launch_args or "",
                                   done_label="Save", symbols=True, limit=240)

    # ------------------------------------------------------------ page
    def background(self) -> str | None:
        return self.w.covers.hero_url(self.e)

    def _to_game(self) -> None:
        e = self.e
        self.w.pop_page()
        if e.id in self.w.running:
            self.w.in_front.go_to_game(e)

    def command(self, name: str) -> str | None:
        r = self._list_command(self.items, "focus", name)
        if r == "back":
            if self.back_to_game and self.e.id in self.w.running:
                self._to_game()                          # opened over the game: B goes back into it
            else:
                self.w.pop_page()
            return None
        return r

    def hit(self, idx: int, click: bool) -> None:
        if 0 <= idx < len(self.items) and self.items[idx].focusable:
            self.focus = idx
            if click and self.items[idx].action:
                self.items[idx].action()

    def hints(self) -> list[tuple[str, str]]:
        back = ("b", "Back to the game" if self.back_to_game and self.e.id in self.w.running else "Back")
        it = self.items[self.focus] if 0 <= self.focus < len(self.items) else None
        if it is not None and it.kind == "choice":
            return [("lr", "Change"), back]
        if it is not None and it.kind == "toggle":
            return [("a", "Switch on/off"), back]
        return [("a", "Select"), back]

    def paint(self, p: QPainter) -> None:
        w = self.w
        s, W, H = self.s, w.width(), w.height()
        y = self._heading(p, "Game settings", self.e.title)
        cw = min(W - 144 * s, 1300 * s)
        rect = QRectF((W - cw) / 2, y + 6 * s, cw, H - 76 * s - 24 * s - y - 6 * s)
        self._list(p, self.items, self.focus, rect, "_gs", focused=w.zone == "main" and w.overlay is None
                   and w.keyboard is None)
