"""Starting a download from couch mode: what is asked first, and the site's page when it is needed."""

from __future__ import annotations

from ezgd.core.fsutil import format_bytes
from ezgd.ui import theme
from ezgd.ui.couch.download_rules import confirm_lines, defaults, must_ask


def start_download(w, game, index: int, on_done=None) -> None:
    """Prepare → start, with a full-screen question only when there is something to decide. Browser-only links
    offer the in-app browser instead."""
    from ezgd.sources.base import ManualActionRequired
    b = w.bridge
    w.menus.busy("Preparing the download…", f"Asking {theme.source_name(game.source)} for the file.")

    def prepared(prep: dict) -> None:
        v = defaults(w.actions.settings, prep.get("title") or game.title)
        lines, problem = confirm_lines(prep, v)

        def go() -> None:
            w.menus.busy("Starting the download…", prep.get("title") or game.title)
            b.call(b.core.start_prepared(prep["token"], v["dest_dir"], selected_files=None,
                                         auto_extract=v["auto_extract"], extract_dest=v["extract_dest"]),
                   lambda snap: _added(w, snap, on_done),
                   lambda e: w.menus.message("Could not start the download", str(e)),
                   owner=w)
        if not problem and not must_ask(w.actions.settings, prep, v):
            go()
            return
        buttons = [] if problem else [("Download", go, "play")]
        w.menus.show(f"Download {prep.get('title') or game.title}?", problem or "", buttons + [
            ("Cancel", w.menus.close, "ghost")], lines=lines)

    def failed(err) -> None:
        if isinstance(err, ManualActionRequired):
            m = (game.download_methods or [None] * (index + 1))[index] if game.download_methods else None
            target = getattr(err, "url", None) or (m.url if m is not None else game.url)
            w.menus.show("This download needs a browser", str(err), [
                ("Open in-app browser", lambda: (w.menus.close(), open_browser(w, game, m, target)), "primary"),
                ("Cancel", w.menus.close, "ghost")])
        else:
            w.menus.message("Could not prepare the download", str(err) or type(err).__name__)
    b.call(b.core.prepare_download(game.id, index), prepared, failed, owner=w)


def start_download_set(w, game, indices: list[int], host: str) -> None:
    """Every part of a multi-part archive, queued one after another (asked once, if there is something to decide)."""
    b = w.bridge
    w.menus.busy("Preparing the download…", f"{game.title}: {len(indices)} parts from {host}.")

    def queue(v: dict, rest: list[int], done: int) -> None:
        if not rest:
            w.menus.close()
            w.toasts.show("All parts queued", f"{game.title}: {done} parts — installed once the last part is in.",
                          "success")
            return
        w.menus.busy(f"Queuing part {done + 1} of {len(indices)}…", game.title)

        def prepared(prep: dict) -> None:
            b.call(b.core.start_prepared(prep["token"], v["dest_dir"], auto_extract=v["auto_extract"],
                                         extract_dest=v["extract_dest"]),
                   lambda snap: (w.actions.download_added.emit(snap), queue(v, rest[1:], done + 1)),
                   lambda e: w.menus.message(f"Could not queue part {done + 1}", str(e)), owner=w)
        b.call(b.core.prepare_download(game.id, rest[0]), prepared,
               lambda e: w.menus.message(f"Could not prepare part {done + 1}", str(e)), owner=w)

    def first(prep: dict) -> None:
        v = defaults(w.actions.settings, prep.get("title") or game.title)
        sizes = [game.download_methods[i].size_bytes for i in indices]
        total, one = sum(x or 0 for x in sizes), prep.get("size")
        if all(sizes):                    # the room is needed for all of them, not for the first
            prep = dict(prep, size=total)
            if one and prep.get("install_size") and prep.get("install_size_guessed"):
                prep["install_size"] = int(prep["install_size"] / one * total)
        lines, problem = confirm_lines(prep, v)
        lines[0] = ("Parts", f"{len(indices)} from {host}")
        if total:
            lines[1] = ("Size", format_bytes(total))

        def go() -> None:
            w.menus.busy("Starting the download…", game.title)
            b.call(b.core.start_prepared(prep["token"], v["dest_dir"], auto_extract=v["auto_extract"],
                                         extract_dest=v["extract_dest"]),
                   lambda snap: (w.actions.download_added.emit(snap), queue(v, indices[1:], 1)),
                   lambda e: w.menus.message("Could not start the download", str(e)), owner=w)
        if not problem and not must_ask(w.actions.settings, prep, v):
            go()
            return
        w.menus.show(f"Download {game.title}?", problem or "", ([] if problem else [("Download all parts", go,
                                                                                     "play")])
                     + [("Cancel", w.menus.close, "ghost")], lines=lines)
    b.call(b.core.prepare_download(game.id, indices[0]), first,
           lambda e: w.menus.message("Could not prepare the download", str(e)), owner=w)


def _added(w, snap: dict, on_done) -> None:
    w.menus.close()
    w.toasts.show("Added to downloads", f"{snap.get('title')} — follow it in Downloads.", "success")
    w.actions.download_added.emit(snap)
    if on_done:
        on_done(snap)


def open_browser(w, game, method, target: str) -> None:
    """Browser-only links: the in-app browser (couch mode steps aside until it is closed)."""
    from ezgd.ui.dialogs import browser
    label = getattr(method, "label", "") or theme.source_name(game.source)
    if not browser.AVAILABLE:
        from ezgd.ui.dialogs.misc import open_url
        open_url(target)
        w.toasts.show("Opened in your browser", "Download it there; then import the file in the Library.", "info")
        w.in_front.step_away("browser")
        return
    dlg = browser.open_browser_download(w.actions, game, target, label, w, app_id_role="couch-browser",
                                        method_url=getattr(method, "url", None))
    if dlg is None:
        return
    from ezgd.ui.couch_browser import CouchBrowser
    w.browser = CouchBrowser(w, dlg)                # full screen over couch mode, the controller drives it
    w.browser.start()
    if target != getattr(method, "url", target):
        w.toasts.show(f"Click “{label}” on the page", f"{label} only accepts visits from the game's page.", "info")
