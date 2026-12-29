"""From a finished download to a game that can be played: unpacking, a repack's installer, its program."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ezgd.ui.couch.part import CouchPart

if TYPE_CHECKING:
    from ezgd.ui.couch.window import CouchWindow


class Installing(CouchPart):
    def __init__(self, w: CouchWindow):
        super().__init__(w)
        self.extraction: dict[int, float] = {}
        self.extraction_info: dict[int, dict] = {}
        self.started: set[int] = set()        # repack installers started from here

    def extraction_state(self, state: dict) -> None:
        lid = state.get("library_id")
        if lid is None:
            return
        if state.get("status") == "running":
            self.extraction[lid] = float(state.get("progress") or 0)
            self.extraction_info[lid] = dict(state)
        else:
            self.extraction.pop(lid, None)
            self.extraction_info.pop(lid, None)
        self.w.update()

    def verify_repack(self, e) -> None:
        self.w.menus.busy("Checking the repack's files…", "This reads every file — a minute for a big game.")

        def got(r: dict) -> None:
            if not r.get("available"):
                self.w.menus.message("Nothing to check against",
                                     "This repack has no checksum list (MD5) to compare with.")
                return
            bad = (r.get("bad") or []) + (r.get("missing") or [])
            if not bad:
                self.w.menus.message("The repack's files are fine", f"All {r.get('checked', 0)} files match.")
            else:
                self.w.menus.message("Some files are damaged or missing",
                                     f"{len(bad)} file(s), e.g. {bad[0]} — download "
                                                                             "the game again (or just those parts).")
        self.bridge.call(self.bridge.core.library_call("verify_repack", e.id), got,
                         lambda err: self.w.menus.message("Could not check the files", str(err)), owner=self.w)

    def mark_installed(self, e) -> None:
        self.bridge.call(self.bridge.core.library_call("mark_installed", e.id),
                         lambda _r: (self.w.menus.close(), self.w.open_setup(e)),
                         lambda err: self.w.menus.message("Could not change that", str(err)), owner=self.w)

    def choose_executable(self, e) -> None:
        self.w.menus.busy("Looking for the game's programs…", e.title)

        def got(cands: list) -> None:
            if not cands:
                self.w.menus.message("No program found",
                                     "No .exe or start script was found in the game's folder. The files "
                                                         "may be missing — uninstall it and download it again.")
                return
            rows = []
            for c in cands[:14]:
                bits = [c.kind] if getattr(c, "kind", "") and c.kind != "game" else []
                bits.append(getattr(c, "reason", "") or "")
                mark = "   ✓" if str(c.path) == (e.executable or "") else ""
                rows.append((c.path.name + mark, lambda c=c: self._set_exe(e, str(c.path)), "ghost",
                             " · ".join(b for b in bits if b)))
            rows.append(("Close", self.w.menus.close, "ghost", ""))
            self.w.menus.menu(f"Which program starts {e.title}?", rows, text="The best guess is first.")
        self.bridge.call(self.bridge.core.library_call("candidates", e.id), got,
                         lambda err: self.w.menus.message("Could not look for programs", str(err)), owner=self.w)

    def _set_exe(self, e, path: str) -> None:
        self.bridge.call(self.bridge.core.library_call("set_executable", e.id, path),
                         lambda _r: (self.w.menus.close(), self.w.toasts.show("Ready to play", e.title, "success")),
                         lambda err: self.w.menus.message("Could not use this program", str(err)), owner=self.w)

    def extract(self, e) -> None:
        self.w.menus.busy("Finding the archive…", e.title)

        def got(archives: list) -> None:
            if not archives:
                self.w.menus.message("No archive found", "The downloaded file was not found. Download the game again.")
                return

            def go() -> None:
                self.bridge.call(self.bridge.core.extract_entry(e.id, archives[0]),
                                 lambda _r: (self.w.menus.close(),
                                             self.w.toasts.show("Installing", e.title, "success")),
                                 lambda err: self.w.menus.message("Could not install", str(err)), owner=self.w)
            self.w.menus.show(f"Install {e.title}?", "The downloaded archive is unpacked into your games folder.",
                              [("Install", go, "primary"), ("Cancel", self.w.menus.close, "ghost")],
                              lines=[("Archive", archives[0])])
        self.bridge.call(self.bridge.core.library_archives(e.id), got,
                         lambda err: self.w.menus.message("Could not find the archive", str(err)), owner=self.w)

    def install_repack(self, e) -> None:
        self.w.menus.busy("Getting the installer ready…", e.title)

        def got(info: dict | None) -> None:
            if not info or info.get("state") != "pending":
                self.w.menus.message("No installer found", "This game does not need installing.")
                return
            lines = [("Installer", info.get("setup", "")), ("Installs to", str(info.get("target") or ""))]
            text = ("The repack's installer opens in its own window (couch mode makes room for it): choose what to "
                    "install and click Install. When it closes, the game is set up for Play. Only run installers "
                    "from sources you trust.")
            buttons = []
            if info.get("md5"):
                buttons.append(("Check files, then install", lambda: self._verify_then_install(e), "primary"))
            buttons.append(("Install now", lambda: self.run_installer(e), "primary" if not info.get("md5")
                            else "ghost"))
            buttons.append(("Cancel", self.w.menus.close, "ghost"))
            self.w.menus.show(f"Install {e.title}?", text, buttons, lines=lines)
        self.bridge.call(self.bridge.core.library_call("installer_info", e.id), got,
                         lambda err: self.w.menus.message("Install", str(err)), owner=self.w)

    def _verify_then_install(self, e) -> None:
        self.w.menus.busy("Checking the repack files…", "This reads every file once; big repacks take a few minutes.")

        def done(r: dict) -> None:
            broken = (r.get("bad") or []) + (r.get("missing") or [])
            if not broken:
                self.w.toasts.show("Repack files are OK", f"{r.get('checked', 0)} file(s) match.", "success")
                self.run_installer(e)
                return
            names = ", ".join(broken[:6]) + ("…" if len(broken) > 6 else "")
            self.w.menus.show("Repack files damaged", f"{len(r.get('bad') or [])} damaged and "
                              f"{len(r.get('missing') or [])} missing file(s): {names}. Installing would most likely "
                              "fail part-way — download those parts again (a torrent re-checks itself).",
                              [("Install anyway", lambda: self.run_installer(e), "danger"),
                               ("Cancel", self.w.menus.close, "ghost")], focus=1)
        self.bridge.call(self.bridge.core.library_call("verify_repack", e.id), done,
                         lambda err: self.w.menus.message("Could not check the files", str(err)), owner=self.w)

    def run_installer(self, e) -> None:
        self.w.menus.busy("Starting the installer…", e.title)

        def ok(_r) -> None:
            self.w.menus.close()
            self.started.add(e.id)
            self.w.toasts.show("Installer started", "Finish it in its window — couch mode comes back when it closes.",
                               "success")
            self.w.in_front.step_away("installer")
        self.bridge.call(self.bridge.core.library_call("run_installer", e.id, True), ok,
                         lambda err: self.w.menus.message("Could not start the installer", str(err)), owner=self.w)

    def install_steam_base(self, e) -> None:
        if not e.game_id:
            self.w.playing.explain(e)
            return

        def done(r: dict) -> None:
            if r.get("opened") == "store" and r.get("url"):
                from ezgd.ui.dialogs.misc import open_url
                open_url(r["url"])
            self.w.toasts.show("Install it in Steam", f"Press “Install” for {r.get('name')} in Steam; the app adds the "
                                                      "fix by itself afterwards.", "info")
            self.w.in_front.step_away("steam")
        self.bridge.call(self.bridge.core.install_steam_base(e.game_id), done,
                         lambda err: self.w.menus.message("Steam", str(err)), owner=self.w)
