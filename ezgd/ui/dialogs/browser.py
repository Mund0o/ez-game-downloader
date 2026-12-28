"""In-app browser for browser-only downloads.

The pop-up is only there for the human part: the user completes any check or captcha and clicks the site's own
download button. As soon as a download starts the pop-up hides itself; the transfer continues in the background
(shown on the Downloads page) and the finished files are added to the library automatically.

Nothing is automated or faked: it is a real Chromium (QtWebEngine) driven by the user, and the transfer is done
by that same browser (its pass/cookies are never copied into another client). Cookies and cache live in memory
only (off-the-record profile, discarded when the app exits); pop-ups to other sites are blocked and sites cannot
use the camera, microphone, location or notifications.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import weakref
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtWidgets import QCheckBox, QDialog, QHBoxLayout, QLineEdit, QMessageBox, QVBoxLayout

from ezgd.core.fsutil import format_bytes
from ezgd.net import adblock, filterlists
from ezgd.ui import gpu
from ezgd.ui.widgets.common import Banner, button, label
from ezgd.ui.window_control import OwnAppId

log = logging.getLogger(__name__)

try:                                    # optional component (PySide6-WebEngine)
    from PySide6.QtWebEngineCore import QWebEngineDownloadRequest, QWebEnginePage, QWebEngineProfile
    from PySide6.QtWebEngineWidgets import QWebEngineView
    AVAILABLE = True
except ImportError:                     # pragma: no cover - depends on the installed Qt modules
    AVAILABLE = False

_PROFILE = None
_PAGES: "weakref.WeakSet | None" = None
_LIVE_PAGES: set = set()
_RETIRED: deque = deque()
MAX_RETIRED_PAGES = 64
_MANAGER: "BrowserDownloads | None" = None


def _host(url: QUrl | str) -> str:
    h = (QUrl(url).host() if isinstance(url, QUrl) else urlsplit(url).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def _site(host: str) -> str:
    """Registrable part of a host (``a.b.example.com`` → ``example.com``); IP addresses stay whole."""
    import ipaddress
    try:
        ipaddress.ip_address(host.strip("[]"))
        return host
    except ValueError:
        pass
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def _is_site_root(url: QUrl, ref_url: str) -> bool:
    """True when ``url`` is the bare root homepage (``/``) of ``ref_url``'s site while ``ref_url`` is a sub-page."""
    if not ref_url or not url.isValid() or url.scheme() not in ("http", "https"):
        return False
    ref = QUrl(ref_url)
    if not ref.isValid() or _site(_host(url)) != _site(_host(ref)):
        return False
    ref_path = (ref.path() or "").rstrip("/")
    cur_path = (url.path() or "").rstrip("/")
    return bool(ref_path) and cur_path == "" and not url.query()


_SPOTLIGHT_JS = r"""
(function (spec) {
  var wantUrl = (spec.url || '').trim();
  var wantPath = (spec.path || '').trim();
  var wantHost = (spec.host || '').toLowerCase();
  var wantFam = (spec.family || '').toLowerCase();
  var links = Array.prototype.slice.call(document.querySelectorAll('a[href]'));
  var best = null, bestScore = 0;
  for (var i = 0; i < links.length; i++) {
    var a = links[i], href = a.href || '';
    if (!href || href.indexOf('javascript:') === 0) continue;
    var score = 0;
    if (wantUrl && href === wantUrl) score = 100;
    else if (wantPath && wantPath.length > 4 && href.indexOf(wantPath) !== -1) score = 90;
    else {
      var h = (a.hostname || '').toLowerCase().replace(/^www\./, '');
      if (wantHost && h === wantHost) score = 70;
      else if (wantFam && h.indexOf(wantFam) !== -1) score = 60;
      else if (wantFam === 'buzzheavier' && h.indexOf('bzzhr') !== -1) score = 60;
    }
    if (score > 0 && a.classList && a.classList.contains('shortc-button')) score += 5;
    if (score > bestScore) { bestScore = score; best = a; }
  }
  if (!best) return false;
  best.style.setProperty('outline', '3px solid #8b5cf6', 'important');
  best.style.setProperty('outline-offset', '4px', 'important');
  best.style.setProperty('box-shadow', '0 0 0 7px rgba(139,92,246,0.32), 0 8px 24px rgba(0,0,0,0.45)', 'important');
  best.style.setProperty('border-radius', '8px', 'important');
  try { best.scrollIntoView({behavior: 'smooth', block: 'center'}); }
  catch (e) { best.scrollIntoView(true); }
  return true;
})
"""


class AdBlockState:
    """Read from Qt WebEngine's IO thread: only immutable values are swapped in, never mutated."""

    def __init__(self):
        self.enabled = True
        self.allowed: frozenset[str] = frozenset()      # sites the user is using right now
        self.counts: dict[str, int] = {}                 # first-party site → requests blocked
        self.lock = threading.Lock()

    def count(self, site: str) -> int:
        with self.lock:
            return self.counts.get(site, 0)

    def add_allowed(self, *sites: str) -> None:
        self.allowed = frozenset(self.allowed | {s for s in sites if s})


ADBLOCK = AdBlockState()
_INTERCEPTOR = None


def set_adblock(on: bool) -> None:
    """The ad blocker was switched in Settings: browser windows that are open follow (their switch too)."""
    if ADBLOCK.enabled == on:
        return
    ADBLOCK.enabled = on
    from PySide6.QtWidgets import QApplication
    for w in QApplication.topLevelWidgets():
        if isinstance(w, BrowserDownloadDialog) and not w.disposed:
            w.shield.blockSignals(True)
            w.shield.setChecked(on)
            w.shield.blockSignals(False)


def profile():
    """One in-memory profile per app run: a check passed once is not repeated for every download."""
    global _PROFILE, _PAGES, _INTERCEPTOR
    if _PROFILE is None:
        gpu.browser_opened()
        _PROFILE = QWebEngineProfile()              # no storage name → off-the-record (memory only)
        _PROFILE.setHttpCacheType(QWebEngineProfile.MemoryHttpCache)
        _PROFILE.setPersistentCookiesPolicy(QWebEngineProfile.NoPersistentCookies)
        _PAGES = weakref.WeakSet()
        _INTERCEPTOR = _AdBlocker()
        _PROFILE.setUrlRequestInterceptor(_INTERCEPTOR)
        _PROFILE.scripts().insert(_click_recorder())
        _PROFILE.scripts().insert(_cosmetic_collector())
        install_gl_guard()
        # the ad blocker's lists are built shortly after the browser opens — not at every app start (where the filter
        # engine held ~80 MB for the whole run), and deferred 150 ms so its GIL lock does not stall window creation
        QTimer.singleShot(150, lambda: threading.Thread(
            target=lambda: (adblock.blocked_domains(), filterlists.warm_up()),
            name="adblock-lists", daemon=True).start())
    return _PROFILE


class _GLGuard(QObject):
    """Releases the current OpenGL context just before a browser view or page is hidden, closed or deleted.

    With GPU acceleration every view draws through its own OpenGL context, and the last one to draw stays
    current. When a view goes away, WebEngine frees its GPU resources with its own context and then switches back
    to the one that was current — if that belonged to a view already gone, switching back fails and Qt aborts the
    whole app ("Failed to restore OpenGL context after clean-up.": the app died quitting after the in-app browser
    had been used, EZGD-ABRT-F8E5FD). Closing three GPU-drawn views in a row aborted 5 of 6 times; with this guard
    0 of 6. With nothing current there is nothing to switch back to."""

    _EVENTS = None

    def eventFilter(self, obj, ev) -> bool:                  # noqa: N802
        if _GLGuard._EVENTS is None:
            from PySide6.QtCore import QEvent
            _GLGuard._EVENTS = (QEvent.Type.Hide, QEvent.Type.Close, QEvent.Type.DeferredDelete)
        if ev.type() in _GLGuard._EVENTS:
            _release_gl()
        return False


_GUARD: _GLGuard | None = None


def install_gl_guard(obj=None) -> None:
    """The guard on a browser view or page (only those: an app-wide filter would run for every event of every
    widget)."""
    global _GUARD
    if _GUARD is None:
        _GUARD = _GLGuard()
    if obj is not None:
        obj.installEventFilter(_GUARD)


# remembers what the user actually pressed (link / form target) so a new window that goes somewhere else — the
# "pop-under" a page script opens on any click — can be told apart from the user's own new-tab link. Pop-under
# scripts usually fire on mouse/pointer *down*, before the click, so presses are recorded too. It runs in an
# isolated world: page scripts cannot see or switch off its listeners or its console.
_CLICK_JS = r"""
(function () {
  if (window.__ezgdClicks) return; window.__ezgdClicks = true;
  var dbg = console.debug.bind(console);
  function rec(href) { try { dbg('__ezgd_click__ ' + (href || '')); } catch (e) {} }
  function target(t) {
    var a = t && t.closest ? t.closest('a[href]') : null;
    if (a) return a.href;
    var f = t && t.closest ? t.closest('form') : null;
    return f && f.action ? f.action : '';
  }
  ['pointerdown', 'mousedown', 'touchstart', 'auxclick', 'click'].forEach(function (ev) {
    window.addEventListener(ev, function (e) { rec(target(e.target)); }, true);
  });
  window.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' || e.key === ' ') rec(target(document.activeElement));
  }, true);
  window.addEventListener('submit', function (e) { var f = e.target; rec(f && f.action ? f.action : ''); }, true);
})();
"""


def _script(name: str, source: str, world, sub_frames: bool, point=None):
    from PySide6.QtWebEngineCore import QWebEngineScript
    s = QWebEngineScript()
    s.setName(name)
    s.setSourceCode(source)
    s.setInjectionPoint(point if point is not None else QWebEngineScript.DocumentCreation)
    s.setWorldId(world)
    s.setRunsOnSubFrames(sub_frames)
    return s


def _click_recorder():
    from PySide6.QtWebEngineCore import QWebEngineScript
    return _script("ezgd-click-recorder", _CLICK_JS, QWebEngineScript.ApplicationWorld, True)


def _cosmetic_collector():
    from PySide6.QtWebEngineCore import QWebEngineScript
    return _script("ezgd-cosmetic-collector", filterlists.COLLECT_JS, QWebEngineScript.ApplicationWorld, False)


# programs are never what a game page hands out; on file hosts they are "download" ads
BLOCKED_DOWNLOADS = (".exe", ".msi", ".scr", ".com", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".jar", ".apk", ".dmg",
                     ".pkg", ".deb", ".rpm", ".appimage", ".sh", ".lnk", ".reg")
GESTURE_SECONDS = 2.5          # a new window this soon after a press counts as the result of that press
_FILE_URL = re.compile(r"\.(rar|zip|7z|tar|gz|xz|bz2|zst|iso|bin|\d{3}|r\d{2}|part\d+\.rar)(?:$|[?#])", re.I)


def _looks_like_file(url: QUrl) -> bool:
    """A direct file link (what a host's download button finally goes to)."""
    return bool(_FILE_URL.search(url.path() or ""))      # by extension only: "/download-now" pages are ads


def _real_href(href: str, current: QUrl) -> str:
    """The pressed link's target, or "" when it is a button in disguise (``#``, ``javascript:``, same page)."""
    if not href or href.lower().startswith(("javascript:", "about:")):
        return ""
    if href.split("#", 1)[0] == current.toString().split("#", 1)[0]:
        return ""                                   # href="#…": scripts decide where it goes
    return href
PROBATION_SECONDS = 6          # a blank pop-up must go somewhere acceptable within this time
HANG_SECONDS = 8               # a page whose script does not answer for this long is offered to be stopped
HANG_STOP_SECONDS = 15         # … and is stopped by itself after this long
RETIRE_SECONDS = 5.0           # a closed tab is deleted this long after it was taken out of use (see _retire)

if AVAILABLE:
    from PySide6.QtWebEngineCore import QWebEngineScript, QWebEngineSettings, QWebEngineUrlRequestInterceptor

    class _AdBlocker(QWebEngineUrlRequestInterceptor):
        """Drops ad / pop-under / tracker / malware requests: the domain list plus EasyList-style filter lists.

        Qt WebEngine calls this on the GUI thread, so the filter engine is only ever used from one thread."""

        def interceptRequest(self, info):
            if not ADBLOCK.enabled:
                return
            url = info.requestUrl()
            host = url.host()
            if not host:
                return
            rtype = int(info.resourceType().value)
            if rtype in (0, 19):
                return                           # whole pages: decided in acceptNavigationRequest (with a notice)
            first = info.firstPartyUrl()
            hit = ("domain list" if adblock.is_blocked(host, ADBLOCK.allowed) else filterlists.blocked(
                url.toString(), first.toString(), filterlists.QT_TYPES.get(rtype, "other")))
            if hit:
                info.block(True)
                log.debug("blocked %s (%s)", url.toString()[:160], hit)
                site = _site(_host(first) or host)
                with ADBLOCK.lock:
                    ADBLOCK.counts[site] = ADBLOCK.counts.get(site, 0) + 1

    class _Page(QWebEnginePage):
        """A tab in the pop-up. New windows the user clicked open as another tab; script pop-ups are blocked.

        Nothing a page does can lock the window: alert/confirm/prompt never open modal boxes (their text is shown
        in the notice bar), full-screen requests are refused and log-in boxes are cancelled. Parented to the shared
        profile (not the dialog) so a retired page stays valid until shutdown and never leaves a dangling C++ pointer
        inside queued downloadRequested events."""

        def __init__(self, prof, owner):
            super().__init__(prof, None)
            _LIVE_PAGES.add(self)
            self.owner = owner
            self.closing = False                              # hidden by window.close(): may still finish a download
            self.retired = False                              # stopped and parked in _RETIRED (see _retire)
            self.probation: tuple[str, float] | None = None   # blank pop-up: (href pressed, deadline)
            self.cosm_exceptions: set[str] = set()
            self.cosm_generic = True
            self.cosm_sent: set[str] = set()
            self.permissionRequested.connect(lambda perm: perm.deny())     # camera, location, notifications…
            self.settings().setAttribute(QWebEngineSettings.JavascriptCanOpenWindows, True)
            self.settings().setAttribute(QWebEngineSettings.FullScreenSupportEnabled, False)
            # (a closed or retired tab's own UI requests are dropped: a new window from it is never opened)
            self.newWindowRequested.connect(lambda req: o._new_window(req, self) if (o := self._live_owner()) else None)
            self.fullScreenRequested.connect(lambda req: req.reject())
            self.windowCloseRequested.connect(lambda: o._close_tab(self) if (o := self._live_owner()) else None)
            self.renderProcessTerminated.connect(
                lambda status, code: o._page_crashed(self, status) if (o := self._live_owner()) else None)
            self.authenticationRequired.connect(lambda _url, _auth: o._show_notice(
                "The page asked for a user name and password — cancelled (download sites never need one).")
                if (o := self._live_owner()) else None)
            self.proxyAuthenticationRequired.connect(lambda *_a: None)
            for name in ("fileSystemAccessRequested", "registerProtocolHandlerRequested"):
                sig = getattr(self, name, None)
                if sig is not None:
                    sig.connect(lambda req: req.reject())

        def _live_owner(self, allow_closing: bool = False):
            import shiboken6
            o = self.owner
            if self.retired or (self.closing and not allow_closing) or o is None:
                return None
            if not shiboken6.isValid(o) or getattr(o, "disposed", False):
                return None
            return o

        # --- page dialogs: shown in the notice bar, never modal
        def javaScriptAlert(self, origin, message):
            if (o := self._live_owner()) is not None:
                o._page_message(self, message)

        def javaScriptConfirm(self, origin, message):
            if (o := self._live_owner()) is not None:
                o._page_message(self, message, asked=True)
            return False

        def javaScriptPrompt(self, origin, message, default):
            if (o := self._live_owner()) is not None:
                o._page_message(self, message, asked=True)
            return False, ""

        def javaScriptConsoleMessage(self, level, message, line, source):
            o = self._live_owner()
            if o is None:
                return
            if message.startswith("__ezgd_click__ "):
                o._clicked(message[len("__ezgd_click__ "):])
            elif message.startswith("__ezgd_cosm__ "):
                o._cosmetic(self, message[len("__ezgd_cosm__ "):])
            # page console output is not logged

        def acceptNavigationRequest(self, url, nav_type, is_main_frame):
            if self.retired:
                return url.toString() == "about:blank"   # allow blanking on retire; block every real navigation
            o = self._live_owner(allow_closing=True)
            if o is None:
                return False
            if is_main_frame:
                verdict = o._navigation(self, url, nav_type)
                if verdict is not None:
                    if not self.closing:
                        o._show_notice(verdict)
                    return False
                if not self.closing:
                    o._prepare_cosmetics(self, url)
            return super().acceptNavigationRequest(url, nav_type, is_main_frame)


# ------------------------------------------------------------------ transfers
LIVE = ("downloading", "queued", "paused")           # BrowserDownload.state while it is not finished


@dataclass
class BrowserDownload:
    id: int
    req: object
    game: object
    host: str
    session: "BrowserDownloadDialog"
    started: float = field(default_factory=time.monotonic)
    speed: float = 0.0
    _last: tuple[float, int] = (0.0, 0)
    counted: int = 0                    # bytes already counted for the Downloads page (_count)
    library: str = ""                   # "", "adding", "added", "failed: …"
    final: dict | None = None           # copied when finished: Qt deletes the request with its page
    note: str = ""                      # why it is not simply downloading (its connection dropped, …)
    retry_at: float = 0.0               # when it is tried again after a dropped connection (0: not waiting)
    retries: int = 0                    # tries since the last byte came in
    gave_up: bool = False               # out of tries: waits for the player's Resume (shown as paused)
    paused: bool = False                # by the player
    queued: bool = False                # held back by the app: "downloads at once" are running already
    lost_at: int = -1                   # bytes it had when its connection last dropped

    def freeze(self) -> None:
        r = self.req
        state = {QWebEngineDownloadRequest.DownloadCompleted: "completed",
                 QWebEngineDownloadRequest.DownloadCancelled: "cancelled"}.get(r.state(), "failed")
        self.final = {"name": r.downloadFileName(), "path": Path(r.downloadDirectory()) / r.downloadFileName(),
                      "state": state, "received": r.receivedBytes(), "total": r.totalBytes(),
                      "error": r.interruptReasonString() if state == "failed" else ""}
        self.speed = 0.0

    @property
    def name(self) -> str:
        return self.final["name"] if self.final else self.req.downloadFileName()

    @property
    def path(self) -> Path:
        return self.final["path"] if self.final else Path(self.req.downloadDirectory()) / self.req.downloadFileName()

    @property
    def partial(self) -> Path:
        """The file the browser's engine writes until the download is done (``big.zip.download``)."""
        return self.path.with_name(self.path.name + ".download")

    @property
    def state(self) -> str:
        if self.final:
            return self.final["state"]
        return "paused" if self.paused or self.gave_up else "queued" if self.queued else "downloading"

    @property
    def error(self) -> str:
        return self.final["error"] if self.final else ""

    def snapshot(self) -> dict:
        if self.final:
            total, got = self.final["total"], self.final["received"]
        else:
            total, got = self.req.totalBytes(), self.req.receivedBytes()
        eta = (total - got) / self.speed if self.speed > 0 and total > 0 else None
        return {"id": self.id, "name": self.name, "game": self.game.title if self.game else "", "host": self.host,
                "state": self.state, "received": got, "total": total if total > 0 else None, "speed": self.speed,
                "eta": eta, "error": self.error, "library": self.library, "path": str(self.path), "note": self.note}


def _plain_name(name: str) -> str:
    """``Game (1).rar`` → ``game.rar``: the browser renames a file it is already saving."""
    return re.sub(r"\s*\(\d{1,2}\)(?=\.[^.]+$|$)", "", name or "").casefold()


def clearable(snap: dict) -> bool:
    return snap["state"] in ("completed", "cancelled") and snap["library"] not in ("adding", "starting the torrent")


class BrowserDownloads(QObject):
    """Owns every in-app browser transfer for the app's lifetime (pop-ups come and go)."""

    changed = Signal()
    RETRY_AFTER = (5, 15, 30, 60, 120)      # s before each try again after a dropped connection; then every 2 min
    RETRY_TRIES = 30                         # … about an hour without a byte: then it waits for the player's Resume

    def __init__(self, actions):
        super().__init__(actions)
        self.actions = actions
        self.items: dict[int, BrowserDownload] = {}
        self._next = 1
        self._stopping = False
        self._entries: dict[str, int] = {}          # game id → library entry created from browser downloads
        profile().downloadRequested.connect(self._requested)
        self.changed.connect(actions.browser_downloads_changed.emit)
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)

    def dest_for(self, game) -> Path:
        """Where a download from the in-app browser goes: like every download, the game's own folder in the
        installation folder (or the download folder when that is switched off). It used to be one shared "Browser
        downloads" folder, where the archives stayed after the game was installed."""
        from ezgd.core.fsutil import safe_dirname
        st = self.actions.settings
        if st.get("downloads_in_game_folder", True) and st.get("install_dir"):
            base = Path(st["install_dir"])
            return base / safe_dirname(game.title) if game is not None and game.title else base / "Browser downloads"
        return Path(st.get("download_dir") or Path.home() / "Downloads")

    def active(self) -> int:
        return sum(1 for d in self.items.values() if d.state in LIVE)

    def _fill_slots(self) -> None:
        """Start as many downloads as "downloads at once" allows, together with the download queue's (DownloadSlots);
        the others are held, in the order they were clicked. The browser's engine starts every download by itself: a
        held one is paused with its connection open, and continues where it is when it is its turn."""
        downloads = getattr(self.actions.core, "downloads", None)
        if downloads is None or self._stopping:
            return                                   # (the core is still starting, or has stopped)
        slots = downloads.slots
        live = [d for d in self.items.values() if d.final is None]
        ready = [d for d in live if not d.paused and not d.gave_up]
        with slots.lock:
            running = [d for d in ready if not d.queued]
            limit = max(1, slots.limit())
            back, running = running[limit:], running[:limit]
            for d in back:
                d.queued = True
            waiting = [d for d in ready if d.queued]
            start = [] if back else waiting[:max(0, limit - slots.queue_running - len(running))]
            for d in start:
                d.queued = False
            slots.browser_running = len(running) + len(start)
            slots.browser_waiting = len(waiting) - len(start)
            slots.browser_files = tuple((d.game.id if d.game is not None else None, d.name) for d in live)
        for d in back:
            d.retry_at, d.note = 0.0, ""
            d.req.pause()
            log.info("browser download: %s waits for its turn (%d at once)", d.name, limit)
        for d in start:
            if d.req.state() == QWebEngineDownloadRequest.DownloadInterrupted:
                d.note = "connection lost — trying again now"      # (the host closed it while it was held)
            d.req.resume()
            log.info("browser download: %s goes on, it is its turn", d.name)

    def _session_for(self, page) -> "BrowserDownloadDialog | None":
        while page is not None:
            if isinstance(page, _Page):
                return page.owner
            page = page.parent() if isinstance(page.parent(), QWebEnginePage) else None
        return None

    def _requested(self, req) -> None:
        import shiboken6
        session = self._session_for(req.page())
        if session is None or not shiboken6.isValid(session) or session.disposed:
            req.cancel()                              # not from one of our pop-ups, or from one closed meanwhile
            return
        if req.downloadFileName().lower().endswith(BLOCKED_DOWNLOADS):
            req.cancel()                              # a program, not a game archive: almost always an ad
            session.blocked_download(req.downloadFileName())
            return
        name, url = _plain_name(req.downloadFileName()), req.url().toString()
        if any(d.final is None and (d.req.url().toString() == url or _plain_name(d.req.downloadFileName()) == name)
               for d in self.items.values()):
            req.cancel()                              # already downloading it (a double click, a page asking twice)
            log.info("browser download: %s is already downloading — the second request was dropped", name)
            return
        dest = self.dest_for(session.game)
        dest.mkdir(parents=True, exist_ok=True)
        req.setDownloadDirectory(str(dest))
        from ezgd.installation.volumes import plain_part_name
        plain = plain_part_name(req.downloadFileName())
        if plain != req.downloadFileName() and not (dest / plain).exists():
            req.setDownloadFileName(plain)            # "Game.part2 (1).rar": the name was only taken somewhere else
        req.accept()
        d = BrowserDownload(self._next, req, session.game, _host(req.url()) or session.host_label, session, queued=True)
        self._next += 1
        self.items[d.id] = d
        req.isFinishedChanged.connect(lambda d=d: self._finished(d))
        req.isPausedChanged.connect(self.changed.emit)
        # (after the state: Qt says whether it is finished only once the state has changed)
        req.stateChanged.connect(lambda _s, d=d: QTimer.singleShot(0, self, lambda: self._interrupted(d)))
        self._fill_slots()
        if d.queued:
            req.pause()
        self._timer.start()
        log.info("browser download: %s from %s %s (%s)", req.downloadFileName(), d.host,
                 "waits for its turn" if d.queued else "started",
                 format_bytes(req.totalBytes()) if req.totalBytes() > 0 else "size not given")
        session.download_started(d)
        self.changed.emit()

    def _interrupted(self, d: BrowserDownload) -> None:
        """Its connection dropped: the browser's engine tries once by itself, and a host's one error on the way back
        (HTTP 503, measured) stops the download for good — left "interrupted", waiting for someone to go on, and shown
        here as downloading at 0 B/s, without a word (an AnkerGames download stood still at 31.7 GiB, 2026-10-29). It
        is tried again from where it stopped (the host's byte ranges), after a pause that grows with each try."""
        if d.final is not None or d.req.isFinished() or d.req.state() != QWebEngineDownloadRequest.DownloadInterrupted \
                or d.retry_at or d.gave_up or d.paused or d.queued:
            return
        got = d.req.receivedBytes()
        if got > d.lost_at:
            d.retries = 0                            # it got further since the last drop: a fresh start
        d.lost_at = got
        why = d.req.interruptReasonString()
        if d.retries >= self.RETRY_TRIES:
            d.gave_up = True
            d.note = f"connection lost ({why}) — press Resume to try again"
            log.info("browser download: %s stopped at %s (%s) — %d tries without a byte, waiting for Resume", d.name,
                     format_bytes(got), why, d.retries)
        else:
            wait = self.RETRY_AFTER[min(d.retries, len(self.RETRY_AFTER) - 1)]
            d.retry_at = time.monotonic() + wait
            d.note = f"connection lost — trying again in {wait:.0f} s"
            log.info("browser download: %s stopped at %s of %s (%s) — trying again in %.0f s", d.name,
                     format_bytes(got), format_bytes(d.req.totalBytes()) if d.req.totalBytes() > 0 else "?", why, wait)
        self._timer.start()
        self.changed.emit()

    def _tick(self) -> None:
        now = time.monotonic()
        self._fill_slots()                           # (the limit was changed, or the download queue has room again)
        for d in self.items.values():
            if d.final is None and d.retry_at:
                left = d.retry_at - now
                if left > 0:
                    d.note = f"connection lost — trying again in {left:.0f} s"
                else:
                    d.retry_at, d.note = 0.0, "connection lost — trying again now"
                    d.retries += 1
                    d.req.resume()
            elif d.note and d.final is None and not (d.gave_up or d.paused) and d.req.receivedBytes() > d.lost_at \
                    and d.req.state() == QWebEngineDownloadRequest.DownloadInProgress:
                d.note = ""
                log.info("browser download: %s going again (from %s)", d.name, format_bytes(d.lost_at))
            if d.state == "downloading" and d.final is None:
                t0, b0 = d._last
                got = d.req.receivedBytes()
                if t0:
                    rate = (got - b0) / max(now - t0, 0.001)
                    d.speed = rate if not d.speed else 0.7 * d.speed + 0.3 * rate
                d._last = (now, got)
            else:
                d.speed = 0.0
            if d.final is None:
                self._count(d, d.req.receivedBytes())
        if not self.active():
            self._timer.stop()
        self.changed.emit()

    def _count(self, d: BrowserDownload, got: int) -> None:
        """What came in since the last look, for the Downloads page's speeds (the browser's engine writes it straight
        to the disk). A download that starts over from the beginning counts from there."""
        activity = getattr(getattr(self.actions.core, "downloads", None), "activity", None)
        if activity is not None and got > d.counted:
            activity.received(got - d.counted)
            activity.wrote(got - d.counted)
        d.counted = got

    @staticmethod
    def _drop_partial(d: BrowserDownload) -> None:
        """The part of a cancelled or failed download: the browser's engine leaves it in the game's folder when the
        download was waiting after a dropped connection (measured) — 31.7 GiB of a cancelled AnkerGames download
        stayed — and the in-app browser can never go on with it (its downloads do not outlive the app)."""
        try:
            part = d.partial
            if part.is_file():
                size = part.stat().st_size
                part.unlink()
                log.info("browser download: %s — its unfinished part (%s) was deleted", d.name, format_bytes(size))
        except OSError as exc:
            log.info("browser download: %s — its unfinished part could not be deleted: %s", d.name, exc)

    def _finished(self, d: BrowserDownload) -> None:
        d.freeze()
        self._count(d, d.final["received"])
        d.note, d.retry_at = "", 0.0
        log.info("browser download: %s %s (%s%s)", d.name, d.state, format_bytes(d.final["received"]),
                 f" — {d.error}" if d.error else "")
        if d.state in ("cancelled", "failed"):
            self._drop_partial(d)
        self._fill_slots()                           # the next one's turn
        self.changed.emit()
        if d.state != "completed" and d.game is not None:
            self.actions.bridge.call(self.actions.core.recheck_parts())      # its set may be whole without it
        if d.state == "completed" and d.game is not None:
            # each file goes to the library as soon as it is done; parts of a multi-part archive are
            # collected into one entry and extracted once the last part is in
            self._add_to_library(d.game, [d])
        elif d.state == "failed":
            self.actions.toasts.show("Browser download failed", f"{d.name}: {d.error}", "error")
        import shiboken6
        session = d.session
        if not shiboken6.isValid(session):
            return                      # its window went with the main window (the app closing, the download cancelled)
        if not any(x.state in LIVE for x in self.items.values() if x.session is session):
            session.downloads_settled()

    def _add_to_library(self, game, items: list[BrowserDownload]) -> None:
        for x in [x for x in items if x.path.suffix.lower() == ".torrent" and x.path.is_file()]:
            items = [i for i in items if i is not x]
            self._start_torrent(game, x)          # a site's .torrent file: the built-in engine downloads the game
        if not items:
            return
        runnable = (".exe", ".msi", ".bat", ".cmd", ".sh")
        files = [x for x in items if x.path.is_file() and x.path.suffix.lower() not in runnable]
        for x in items:
            if x not in files:
                x.library = "not added (not an archive)"
        if not files:
            self.changed.emit()
            return
        for x in files:
            x.library = "adding"
        self.changed.emit()
        core = self.actions.core

        def ok(r: dict) -> None:
            self._entries[game.id] = r["entry_id"]
            if r.get("parts") and not r.get("complete"):
                for x in files:
                    x.library = f"part added — {r['parts']}"
                self.actions.toasts.show(f"{r['title']}: {r['parts']}",
                                         "Download the remaining parts; the game is extracted when the last one "
                                         "is in.", "info")
            else:
                for x in files:
                    x.library = "added"
                how = "SHA-256 matches the site's published value. " if r.get("verified") else ""
                self.actions.toasts.show("Added to your Library", f"{r['title']} — {how}"
                                         + ("Extracting now…" if r.get("extracting") else ""), "success")
            self.changed.emit()

        def failed(err: BaseException) -> None:
            for x in files:
                x.library = f"failed: {err}"
            self.actions.fail("Could not add to the Library", err)
            self.changed.emit()
        from ezgd.installation.volumes import volume_of
        # (one file per finished download; noted first, so an app that closes meanwhile takes it up on the next start)
        for x in files:
            entry_id = None if volume_of(x.path) else self._entries.get(game.id)      # e.g. the fix, later
            core.pending_imports.add(x.path, game.id, entry_id)
            self.actions.bridge.call(core.import_browser_download(game.id, str(x.path), entry_id), ok, failed)

    def _start_torrent(self, game, x: BrowserDownload) -> None:
        x.library = "starting the torrent"
        self.changed.emit()

        def ok(_task) -> None:
            # the game now downloads as an ordinary torrent in Downloads: the finished .torrent file was a second
            # row for the same game there ("it shows twice" after a couch-mode download)
            self.items.pop(x.id, None)
            self.actions.toasts.show("Torrent started", f"{game.title} is downloading with the built-in torrent "
                                                        "engine — see Downloads.", "success")
            self.changed.emit()

        def failed(err: BaseException) -> None:
            x.library = f"failed: {err}"
            self.actions.fail("Could not start the torrent", err)
            self.changed.emit()
        core = self.actions.core
        core.pending_imports.add(x.path, game.id)
        self.actions.bridge.call(core.import_browser_download(game.id, str(x.path)), ok, failed)

    # commands from the Downloads page
    def _running(self, did: int):
        d = self.items.get(did)
        return d.req if d is not None and d.final is None else None

    def pause(self, did: int) -> None:
        if (r := self._running(did)) is not None:
            d = self.items[did]
            d.paused, d.retry_at, d.note = True, 0.0, ""         # (also not tried again after a dropped connection)
            r.pause()
            self._fill_slots()
            self.changed.emit()

    def resume(self, did: int) -> None:
        if (r := self._running(did)) is not None:
            d = self.items[did]
            if d.paused or d.gave_up:
                d.paused = d.gave_up = False
                d.retries, d.note = 0, ""
                d.queued = True                                  # goes on now, or when it is its turn
            self._fill_slots()
            self._timer.start()
            self.changed.emit()

    def cancel(self, did: int) -> None:
        if (r := self._running(did)) is not None:
            r.cancel()

    def remove(self, did: int) -> None:
        d = self.items.get(did)
        if d is not None and d.final is not None:
            del self.items[did]
            self.changed.emit()

    def cancel_running(self) -> None:
        """The user's "Cancel all": the held ones first, so none starts when another makes room."""
        for d in sorted((d for d in self.items.values() if d.final is None), key=lambda d: not d.queued):
            self.cancel(d.id)

    def clear_finished(self) -> None:
        """Finished and cancelled ones leave the list; the files stay. Not one on its way into the Library."""
        for did in [i for i, d in self.items.items() if clearable(d.snapshot())]:
            self.remove(did)

    def snapshots(self) -> list[dict]:
        return [d.snapshot() for d in self.items.values()]

    def cancel_all(self) -> None:
        self._stopping = True                        # (nobody's turn any more)
        for d in self.items.values():
            if d.final is None:
                d.req.cancel()
                self._drop_partial(d)                # (the app is closing: its end may never be handled)


def manager(actions) -> BrowserDownloads | None:
    global _MANAGER
    if not AVAILABLE:
        return None
    import shiboken6
    if _MANAGER is None or not shiboken6.isValid(_MANAGER) or _MANAGER.actions is not actions:
        if _MANAGER is not None and shiboken6.isValid(_MANAGER):
            try:
                profile().downloadRequested.disconnect(_MANAGER._requested)
            except (RuntimeError, TypeError):
                pass
        _MANAGER = BrowserDownloads(actions)          # one per main window (normally exactly one per run)
    return _MANAGER


# --------------------------------------------------------------------- pop-up
class BrowserDownloadDialog(OwnAppId, QDialog):
    """Only for the user's part: the check and the click. Hides itself as soon as a download starts."""

    went_away = Signal()            # hidden (a download started) or closed — couch mode comes back then
    embedded = False                # shown inside the game's window instead of one of its own (see embed)

    def __init__(self, actions, game, url: str, host_label: str, parent=None, method_url: str | None = None):
        super().__init__(parent)
        self.actions = actions
        self.game = game
        self.host_label = host_label
        self.start_url = url
        self.method_url = method_url or url
        self._bounce_recovered = False
        self._search_recovered = False
        self.allowed_sites = {s for s in (_site(_host(url)), _site(_host(game.url)),
                                          _site(_host(self.method_url))) if s}
        ADBLOCK.enabled = bool(actions.settings.get("browser_adblock", True))
        ADBLOCK.add_allowed(*self.allowed_sites)
        self._last_click: tuple[str, float] = ("", 0.0)
        self._popups_blocked = 0
        self._pending: list = []                     # blank pop-ups waiting to show where they go
        self._ping_sent = 0.0
        self._ping_page = None
        self._hang_shown = False
        self.disposed = False                        # closed for good: deleted once its pages are (see _dispose)
        self.manager = manager(actions)
        self.started: list[BrowserDownload] = []
        self.opened_over = None                      # the modal window it was opened from (see show_clickable)
        self.all_started = False                     # the whole game is on its way: the game page may close too
        self.setWindowTitle(f"{host_label} — {game.title}")
        self.resize(1100, 820)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)
        self._banner = Banner("info", "Do the “I'm not a robot” check if one appears, then click the site's own "
                                      "download button. This window closes by itself once the download starts — it "
                                      "continues on the Downloads page and is added to your Library when done.")
        lay.addWidget(self._banner)
        self.zoom = 1.0
        from PySide6.QtWidgets import QWidget
        self._bar_widget = QWidget(self)
        bar = QHBoxLayout(self._bar_widget)
        bar.setContentsMargins(0, 0, 0, 0)
        bar.addWidget(button("", "retry", "ghost", tooltip="Back", on_click=self.back))
        bar.addWidget(button("", "refresh", "ghost", tooltip="Reload", on_click=lambda: self.current.triggerAction(QWebEnginePage.Reload)))
        self.address = QLineEdit(url)
        self.address.setStyleSheet("font-family: monospace;")
        self.address.setToolTip("You can paste a link here and press Enter")
        self.address.returnPressed.connect(self._go)
        bar.addWidget(self.address, 1)
        bar.addWidget(button("Open in my browser", "external", "ghost",
                             tooltip="Open this page in your normal browser instead; afterwards use “Import "
                                     "downloaded file…” on the game page",
                             on_click=self._external))
        self.shield = QCheckBox("Ad blocker")
        self.shield.setChecked(ADBLOCK.enabled)
        self.shield.setToolTip("Blocks ad, pop-up and tracker sites (StevenBlack hosts list) and pop-unders that "
                               "open when you click on a page. Turn it off if a site does not work, then reload.")
        self.shield.toggled.connect(self._toggle_adblock)
        bar.addWidget(self.shield)
        self.shield_count = label("", "small")
        bar.addWidget(self.shield_count)
        self.cancel_btn = button("Cancel", variant="ghost", on_click=self.close)
        bar.addWidget(self.cancel_btn)
        lay.addWidget(self._bar_widget)
        self._shield_timer = QTimer(self)
        self._shield_timer.setInterval(1000)
        self._shield_timer.timeout.connect(self._update_shield)
        self._shield_timer.start()
        self._watch = QTimer(self)
        self._watch.setInterval(2500)
        self._watch.timeout.connect(self._watchdog)
        self._watch.start()
        self.notice = Banner("warning", "")
        self.notice.hide()
        lay.addWidget(self.notice)
        # one view per tab, switched in a stack: a page is never moved to another view (re-attaching a page whose
        # navigation was blocked while it was in the background crashes Qt WebEngine)
        from PySide6.QtWidgets import QStackedWidget
        self.stack = QStackedWidget(self)
        self._views: dict = {}
        self._closed: list = []                       # tabs left with Back: kept until the window goes
        self._closing: list = []                      # tabs hidden by window.close(): kept until the window goes
        self.page = _Page(profile(), self)
        _PAGES.add(self.page)
        install_gl_guard(self.page)
        self.tabs: list = [self.page]                 # pages opened by the user's clicks, newest last
        self._attach(self.page)
        self.page.loadFinished.connect(self._verify_and_spotlight)
        lay.addWidget(self.stack, 1)
        self.view.load(QUrl(url))

    # ------------------------------------------------------------ navigation
    @property
    def view(self):
        return self.stack.currentWidget()

    @property
    def current(self):
        v = self.view
        return v.page() if v is not None else self.page

    def _attach(self, page):
        import shiboken6
        v = QWebEngineView(self.stack)
        install_gl_guard(v)
        v.setPage(page)
        if self.zoom != 1.0:
            v.setZoomFactor(self.zoom)
        for sig in (page.loadStarted, page.loadFinished):
            sig.connect(lambda *_a, page=page: self._page_loading(page)
                        if shiboken6.isValid(self) and not self.disposed else None)
        v.urlChanged.connect(lambda u, v=v: self.address.setText(u.toString())
                             if shiboken6.isValid(self) and not self.disposed and v is self.stack.currentWidget()
                             else None)
        self.stack.addWidget(v)
        self._views[page] = v
        return v

    def _switch_to(self, page) -> None:
        v = self._views.get(page) or self._attach(page)
        self.stack.setCurrentWidget(v)
        self.address.setText(page.url().toString())

    def _detach_view(self, page) -> None:
        v = self._views.pop(page, None)
        if v is not None:
            self.stack.removeWidget(v)
            v.hide()
            v.deleteLater()

    def _verify_and_spotlight(self, ok: bool) -> None:
        """Verify the loaded page did not bounce back to a generic site homepage (e.g. SteamRIP mirrors redirecting
        direct visits to https://steamrip.com/), and scroll/highlight the matching mirror button on the game page."""
        import json
        import shiboken6
        from urllib.parse import quote_plus
        from ezgd.sources import hosts
        if not ok or self.disposed or not shiboken6.isValid(self) or not shiboken6.isValid(self.page):
            return
        cur = self.page.url()
        game_url = getattr(self.game, "url", "") or ""
        if _is_site_root(cur, game_url):
            start_norm = self.start_url.rstrip("/")
            game_norm = game_url.rstrip("/")
            if not self._bounce_recovered and start_norm != game_norm:
                self._bounce_recovered = True
                hosts.remember_source_page_host(_host(self.method_url or self.start_url))
                self._show_notice(
                    f"{self.host_label} redirected direct visits to the site's home page — opened "
                    f"“{self.game.title}”'s page instead so you can click its download button."
                )
                self.page.load(QUrl(game_url))
                return
            if not self._search_recovered and getattr(self.game, "source", "") == "steamrip" and self.game.title:
                self._search_recovered = True
                search_url = f"{cur.scheme()}://{cur.host()}/?s={quote_plus(self.game.title)}"
                self._show_notice(
                    f"That link redirected to the SteamRIP home page — searched SteamRIP for “{self.game.title}” "
                    "so you can open the game directly."
                )
                self.page.load(QUrl(search_url))
                return
        if self.method_url and cur.toString().rstrip("/") != self.method_url.rstrip("/") \
                and _site(_host(cur)) == _site(_host(game_url)):
            m_host = _host(self.method_url)
            spec = {"url": self.method_url, "path": urlsplit(self.method_url).path or "",
                    "host": m_host, "family": hosts.host_family(m_host) or "", "label": self.host_label}

            def on_highlighted(found) -> None:
                if found and shiboken6.isValid(self) and not self.disposed:
                    self._banner.set_text(
                        f"Opened “{self.game.title}”'s page and highlighted “{self.host_label}” below — click it to "
                        "start the download (this window hides automatically once the transfer begins).",
                        "info",
                    )

            try:
                self.page.runJavaScript(f"{_SPOTLIGHT_JS}({json.dumps(spec)})", 0, on_highlighted)
            except RuntimeError:
                pass

    def _drop(self, page, stop: bool = True) -> None:
        """Close a tab and its view: delete the view first, then retire the page into _RETIRED."""
        self._detach_view(page)
        _retire(page, stop=stop)

    def _clicked(self, href: str) -> None:
        self._last_click = (href, time.monotonic())

    def _gesture(self) -> tuple[str, bool]:
        """(href of the last press, whether it was recent enough to explain a new window)."""
        href, at = self._last_click
        return href, time.monotonic() - at <= GESTURE_SECONDS

    def _acceptable(self, url: QUrl, opener: QUrl, user_initiated: bool) -> tuple[bool, str]:
        """May a new window / pop-up tab go to ``url``? (reason when not)"""
        site = _site(_host(url))
        if ADBLOCK.enabled and (adblock.is_blocked(url.host(), ADBLOCK.allowed)
                                or filterlists.popup_blocked(url.toString(), opener.toString())):
            return False, "ad blocker"
        if site in self.allowed_sites:
            return True, ""
        if not user_initiated:
            return False, "opened by the page, not by you"
        if not ADBLOCK.enabled:
            return True, ""
        href, recent = self._gesture()
        if not recent:
            return False, "opened by the page without you pressing a link to it"
        href = _real_href(href, opener)
        if _looks_like_file(url):
            return True, ""                           # the file itself, right after the user's press
        if href and (QUrl(href) == url or _site(_host(QUrl(href))) == site):
            return True, ""                           # the link / form the user pressed
        if not href and site == _site(_host(opener)):
            return True, ""                           # a button on this site opening this site
        return False, "a pop-under: the page opened it when you clicked something else"

    def _new_window(self, req, opener_page=None) -> None:
        """A link/button that opens a new tab: follow it if the user clicked it; block script pop-ups."""
        url = req.requestedUrl()
        opener = (opener_page or self.current).url()
        blank = url.isEmpty() or url.scheme() in ("about", "") or url.toString() in ("about:blank", "about:srcdoc")
        if blank:
            # window.open('') and then sent somewhere by script: decided when it navigates
            if not req.isUserInitiated() and ADBLOCK.enabled:
                return self._blocked_popup(url, "opened by the page, not by you")
            tab = _Page(profile(), self)
            _PAGES.add(tab)
            install_gl_guard(tab)
            tab.probation = (self._gesture()[0], time.monotonic() + PROBATION_SECONDS)
            req.openIn(tab)
            self._pending.append(tab)
            QTimer.singleShot(int(PROBATION_SECONDS * 1000) + 200, self, lambda t=tab: self._expire_probation(t))
            return
        wanted, why = self._acceptable(url, opener, req.isUserInitiated())
        if wanted:
            self._open_tab(req, url)
        else:
            self._blocked_popup(url, why)

    def _open_tab(self, req, url: QUrl) -> None:
        self.allowed_sites.add(_site(_host(url)))
        ADBLOCK.add_allowed(_site(_host(url)))
        tab = _Page(profile(), self)
        _PAGES.add(tab)
        install_gl_guard(tab)
        req.openIn(tab)                          # keeps POST data / opener, e.g. a host's download form
        self._show_tab(tab, url)

    def _show_tab(self, tab, url: QUrl | None = None) -> None:
        if tab not in self.tabs:
            self.tabs.append(tab)
        self._switch_to(tab)
        if not tab.url().toString() and url is not None:
            self.address.setText(url.toString())

    def _blocked_popup(self, url: QUrl, why: str) -> None:
        log.info("blocked pop-up to %s (%s)", url.toString()[:200], why)
        self._popups_blocked += 1
        target = _site(_host(url)) or "a blank page"
        self._show_notice(f"Blocked a pop-up to {target} — {why}.", "Open it" if not url.isEmpty() else None,
                          (lambda u=url: self._open(u)) if not url.isEmpty() else None)

    def _expire_probation(self, tab) -> None:
        import shiboken6
        if shiboken6.isValid(tab) and tab.probation is not None and tab in self._pending:
            self._pending.remove(tab)             # a blank pop-up that never went anywhere
            _retire(tab)

    def _navigation(self, page, url: QUrl, nav_type) -> str | None:
        """Main-frame navigation check; returns the notice text when it is blocked."""
        if url.scheme() not in ("http", "https"):
            return None
        if page.probation is not None:             # a blank pop-up going somewhere: was it the user's link?
            href, deadline = page.probation
            page.probation = None
            if page in self._pending:
                self._pending.remove(page)
            self._last_click = (href, time.monotonic()) if time.monotonic() <= deadline else ("", 0.0)
            ok, why = self._acceptable(url, self.current.url(), True)
            if not ok:
                QTimer.singleShot(0, self, lambda p=page: _retire(p))
                self._popups_blocked += 1
                log.info("blocked pop-up to %s (%s)", url.toString()[:200], why)
                return f"Blocked a pop-up to {_site(_host(url))} — {why}."
            self.allowed_sites.add(_site(_host(url)))
            ADBLOCK.add_allowed(_site(_host(url)))
            QTimer.singleShot(0, self, lambda p=page, u=url: None if self.disposed else self._show_tab(p, u))
            return None
        if not ADBLOCK.enabled:
            return None
        site = _site(_host(url))
        if site in self.allowed_sites:
            return None
        current = page.url()
        if adblock.is_blocked(url.host(), ADBLOCK.allowed) or filterlists.popup_blocked(url.toString(),
                                                                                         current.toString()):
            self._popups_blocked += 1
            return f"Blocked a redirect to {site} (ad blocker)."
        # "tab-under" / swapped link: right after the user pressed a link to one site, the page goes to another
        # (Chromium reports such script navigations as link clicks, so the pressed link is what tells them apart)
        if nav_type not in (QWebEnginePage.NavigationTypeLinkClicked, QWebEnginePage.NavigationTypeOther,
                            QWebEnginePage.NavigationTypeFormSubmitted):
            return None                             # typed, back/forward, reload, server redirects
        href, recent = self._gesture()
        href = _real_href(href, current)
        if _looks_like_file(url):
            return None                             # a download button's file link (often via href="#" + script)
        if recent and href and _site(_host(QUrl(href))) != site and _site(_host(current)) != site:
            self._popups_blocked += 1
            log.info("blocked a script redirect to %s after a press on %s", url.toString()[:200], href[:200])
            return f"Blocked a redirect to {site}: the page sent you there when you clicked something else."
        return None

    # --------------------------------------------------- element hiding
    def _prepare_cosmetics(self, page, url: QUrl) -> None:
        """Hide this site's known ad elements as soon as its next page starts (specific filter rules)."""
        page.cosm_sent = set()
        coll = page.scripts()
        for old in coll.find("ezgd-cosmetic-site"):
            coll.remove(old)
        if not ADBLOCK.enabled:
            page.cosm_generic = False
            return
        selectors, exceptions, generichide = filterlists.cosmetic(url.toString())
        page.cosm_exceptions = exceptions
        page.cosm_generic = not generichide
        if selectors:
            coll.insert(_script("ezgd-cosmetic-site", filterlists.style_js(selectors, "site"),
                                QWebEngineScript.ApplicationWorld, False))

    def _cosmetic(self, page, payload: str) -> None:
        """The page reported its classes/ids: hide the ones generic filter rules name as ads."""
        import json
        if not (ADBLOCK.enabled and page.cosm_generic):
            return
        try:
            data = json.loads(payload)
        except ValueError:
            return
        sel = [x for x in filterlists.generic_selectors(list(data.get("c") or []), list(data.get("i") or []),
                                                       page.cosm_exceptions) if x not in page.cosm_sent]
        if sel:
            page.cosm_sent.update(sel)
            page.runJavaScript(filterlists.style_js(sel, "generic"), QWebEngineScript.ApplicationWorld)

    # ------------------------------------------------ page trouble
    def _page_message(self, page, message: str, asked: bool = False) -> None:
        text = " ".join(str(message or "").split())[:240]
        if not text:
            return
        self._show_notice(("The page asked: " if asked else "The page says: ") + f"“{text}”" +
                          (" — answered No (pages cannot open message boxes here)." if asked else ""))

    def _close_tab(self, page) -> None:
        """window.close() from a page: drop that tab (the first page stays). Not stopped or freed on a timer: a page
        that sends itself to a slow file host (>5 s) and closes still gets its download without freeing the page."""
        if page in self._pending:
            self._pending.remove(page)
            page.closing = True
            if page not in self._closing:
                self._closing.append(page)
            return
        if page in self.tabs and len(self.tabs) > 1:
            showing = self.current is page
            self.tabs.remove(page)
            if showing:
                self._switch_to(self.tabs[-1])
            v = self._views.get(page)
            if v is not None:
                self.stack.removeWidget(v)
                v.hide()
            page.closing = True
            if page not in self._closing:
                self._closing.append(page)

    def _page_crashed(self, page, status) -> None:
        if status == QWebEnginePage.NormalTerminationStatus:
            return
        log.warning("browser: the page process of %s ended (%s)%s", page.url().toString()[:200],
                    getattr(status, "name", status), "" if page is self.current else " — a background tab")
        if page is not self.current:
            return
        self._show_notice("The page crashed.", "Reload", lambda: self._replace_current(True))

    def _replace_current(self, reload: bool) -> None:
        """Swap the current tab for a fresh page (a hung or crashed page cannot be revived in place)."""
        old = self.current
        url = old.url()
        tab = _Page(profile(), self)
        _PAGES.add(tab)
        install_gl_guard(tab)
        idx = self.tabs.index(old) if old in self.tabs else -1
        if idx >= 0:
            self.tabs[idx] = tab
        else:
            self.tabs.append(tab)
        self._switch_to(tab)
        self._drop(old)
        self._ping_sent = 0.0
        self.notice.hide()
        if reload and url.isValid() and not url.isEmpty():
            tab.load(url)
        else:
            tab.setHtml("<html><body style='font-family:sans-serif;background:#10131b;color:#c9cfdd;padding:40px'>"
                        "<h2>Page stopped</h2><p>The page stopped responding and was closed. Press Back or paste a "
                        "link above.</p></body></html>")

    def _page_loading(self, page) -> None:
        """A new document drops any answer still pending from the old one: start the hang check afresh."""
        if page is self._ping_page:
            self._ping_sent = 0.0
            if self._hang_shown:
                self._hang_shown = False
                self.notice.hide()

    def _watchdog(self) -> None:
        """Every few seconds: is the page's script still answering? If not, offer to stop it — and when it stays
        frozen, stop it by itself (a hung page also ignores clicks, so the window looked frozen)."""
        if not self.isVisible():
            return
        now = time.monotonic()
        page = self.current
        if self._ping_sent and self._ping_page is page and now - self._ping_sent > HANG_SECONDS:
            if not self._hang_shown:
                self._hang_shown = True
                log.warning("browser: %s is not responding", page.url().toString()[:200])
                self._show_notice("This page is not responding.", "Stop this page",
                                  lambda: self._replace_current(False))
                self.notice.add_action("Reload", lambda: self._replace_current(True))
            elif now - self._ping_sent > HANG_STOP_SECONDS:
                log.warning("browser: stopped %s (no answer for %.0f s)", page.url().toString()[:200],
                            now - self._ping_sent)
                self._replace_current(False)
                self._show_notice("The page stopped responding, so it was closed.", "Reload",
                                  lambda: self._replace_current(True))
            return
        if self._ping_sent and self._ping_page is page:
            return                                  # still waiting for the last answer

        def pong(_r, page=page) -> None:
            import shiboken6
            if not shiboken6.isValid(self):
                return                              # an answer that arrived after the window was closed
            if page is self._ping_page:
                self._ping_sent = 0.0
                if self._hang_shown:
                    self._hang_shown = False
                    self.notice.hide()
        self._ping_page = page
        self._ping_sent = now
        try:
            page.runJavaScript("1", QWebEngineScript.ApplicationWorld, pong)
        except RuntimeError:
            self._ping_sent = 0.0

    def _update_shield(self) -> None:
        if not self.isVisible():
            return
        n = ADBLOCK.count(_site(_host(self.current.url()))) + self._popups_blocked
        self.shield_count.setText(f"{n} blocked" if ADBLOCK.enabled and n else "")

    def _toggle_adblock(self, on: bool) -> None:
        ADBLOCK.enabled = on
        self.actions.settings["browser_adblock"] = on
        try:
            self.actions.bridge.call(self.actions.core.set_setting("browser_adblock", on))
        except Exception:          # settings are a convenience here
            pass
        self.current.triggerAction(QWebEnginePage.Reload)

    def _open(self, url: QUrl) -> None:
        self.notice.hide()
        self.current.load(url)

    def back(self) -> None:
        if self.current.history().canGoBack():
            self.current.triggerAction(QWebEnginePage.Back)
        elif len(self.tabs) > 1 and self.current is self.tabs[-1]:
            self._closed.append(self.tabs.pop())      # back to the page the user clicked from
            self._switch_to(self.tabs[-1])

    def _go(self) -> None:
        url = QUrl.fromUserInput(self.address.text().strip())
        if url.scheme() in ("http", "https"):
            self.current.load(url)

    def _external(self) -> None:
        from ezgd.ui.dialogs.misc import open_url
        open_url(self.current.url().toString() or self.start_url)
        self.actions.toasts.show("Opened in your browser", "When the file has downloaded, use “Import downloaded "
                                 "file…” on the game page.", "info")
        self.close()

    def _show_notice(self, text: str, action: str | None = None, fn=None) -> None:
        self.notice.set_text(text, "warning")
        self.notice.clear_actions()
        if action and fn:
            self.notice.add_action(action, fn)
        self.notice.show()

    def blocked_download(self, name: str) -> None:
        self._show_notice(f"Blocked the download of “{name}”: it is a program, not a game archive — on file hosts "
                          "these are almost always ads. Look for the real download button.")

    # ------------------------------------------------------------- transfers
    def download_started(self, d: BrowserDownload) -> None:
        self.started.append(d)
        if self.isVisible():
            from ezgd.installation.volumes import volume_info
            v = volume_info(d.name)
            self.all_started = v is None             # (a part: the page is needed for the others)
            if d.queued:
                self.actions.toasts.show("Waiting for its turn", f"{d.name} starts by itself when a running download "
                                         "is done (Downloads → At once).", "success")
            elif v is not None:
                self.actions.toasts.show(f"Part {v.index} started", "Get the other parts from the game page too — "
                                         "the game is extracted once the last part is in.", "success")
            else:
                self.actions.toasts.show("Download started", f"{d.name} — see the Downloads page.", "success")
            # hidden, not destroyed: the page stays alive until its downloads are done
            QTimer.singleShot(600, self, self.hide)

    def downloads_settled(self) -> None:
        if not self.isVisible():
            self._dispose()

    def _dispose(self) -> None:
        """Closed for good: detach and delete views first, retire every tab into _RETIRED, then delete the dialog."""
        if self.disposed:
            return
        self.disposed = True
        self._watch.stop()
        self._shield_timer.stop()
        tabs = list(dict.fromkeys(self.tabs + self._pending + self._closed + self._closing))
        for tab in list(self._views):
            self._detach_view(tab)
        for tab in tabs:
            _retire(tab)
        self._pending, self._closed, self._closing = [], [], []
        QTimer.singleShot(500, self, self.deleteLater)

    def hideEvent(self, ev) -> None:
        super().hideEvent(ev)
        if not ev.spontaneous():                     # hidden by the app, not minimised
            self._back_to_page()
        self.went_away.emit()

    def _back_to_page(self) -> None:
        """KWin gives the focus to the window a dialog belongs to when it goes — the main window, raised above the
        game page the browser was opened from; the main window, blocked by that page now hidden behind it, took no
        clicks and refused its ✕ (the app had to be killed after a download, 0.6.5). The page is activated instead.
        (Making the browser the page's own transient window does that too, but it is fixed when the browser's
        native window is made — and opening the browser recreates the main window's, which made Qt close the page.)"""
        import shiboken6
        page = self.opened_over
        self.opened_over = None
        if page is not None and shiboken6.isValid(page) and page.isVisible():
            finished = getattr(page, "download_started", None) if self.all_started else None
            QTimer.singleShot(0, page, finished or (lambda: (page.raise_(), page.activateWindow())))

    def embed(self) -> None:
        """A part of the game's window: that one has the way back, and there is no second window to end up in front."""
        self.embedded = True
        self.setWindowFlags(Qt.Widget)
        self.setAttribute(Qt.WA_Moved)               # (or QDialog would centre itself, away from its place)
        self.cancel_btn.hide()
        self.layout().setContentsMargins(20, 8, 20, 14)
        self._banner.set_text("Do the “I'm not a robot” check if there is one, then click the site's own download button. "
                              "The app takes over from there.", "info")

    def couch_mode(self, zoom: float) -> None:
        """Opened from couch mode: no desktop toolbar (the controller does all of it), pages zoomed for the TV."""
        self._banner.hide()
        self._bar_widget.hide()
        self.layout().setContentsMargins(0, 0, 0, 0)
        self.zoom = zoom
        for v in self._views.values():
            v.setZoomFactor(zoom)

    def closeEvent(self, ev) -> None:
        if any(d.state in ("downloading", "paused") for d in self.started):
            self.hide()                              # downloads keep running; disposed when they finish
            ev.ignore()
            return
        # not QDialog.closeEvent: it turns the close into reject(), whose close() inside a close is dropped — so
        # Alt+F4 / the title bar's ✕ were refused and the window stayed (a friend was locked in it)
        ev.accept()
        self.hide()
        self.went_away.emit()
        self._dispose()

    def reject(self) -> None:          # Esc behaves like Cancel
        self.close()


def existing_manager(actions) -> BrowserDownloads | None:
    """The browser's downloads if the browser has been used this run, else None — without starting the web
    engine (that took 150–200 ms on the UI thread: couch mode asked for it a second after opening, mid-intro)."""
    if not AVAILABLE or _MANAGER is None:
        return None
    import shiboken6
    return _MANAGER if shiboken6.isValid(_MANAGER) and _MANAGER.actions is actions else None


def active_count() -> int:
    """Running in-app browser transfers (for the quit prompt)."""
    if not AVAILABLE or _MANAGER is None:
        return 0
    import shiboken6
    return _MANAGER.active() if shiboken6.isValid(_MANAGER) else 0


def _retire(page, view=None, stop: bool = True) -> None:
    """Take a tab out of use now: delete any view first, stop and blank the page, and keep the page object alive in
    _RETIRED rather than freeing it on a short timer.

    Qt WebEngine (6.12) hands a new download over in a posted C++ event that holds a bare pointer to the page it came
    from. Deleting a page on a 5 s timer still raced slow file hosts or delayed Chromium callbacks, turning into a call
    through freed memory: SIGSEGV in QWebEngineProfilePrivate::downloadRequested inside GameDetailsDialog.exec()
    (EZGD-SEGV-F117EA). Keeping retired pages parked on about:blank in _RETIRED until shutdown (or eviction past
    MAX_RETIRED_PAGES) guarantees no queued C++ callback ever dereferences a freed QWebEnginePage."""
    import shiboken6
    if view is not None and shiboken6.isValid(view):
        view.hide()
        view.deleteLater()
    if page is None or not shiboken6.isValid(page) or getattr(page, "retired", True):
        return
    page.retired = True
    page.closing = True
    page.owner = None
    if stop:
        try:
            page.triggerAction(QWebEnginePage.Stop)
            # its scripts stay: page.scripts().clear() drops the page's entry in Qt's script table, and the next frame
            # made for it (about:blank after a process-isolated site) looks that entry up unchecked — SIGSEGV in
            # UserResourceControllerHost::…::RenderFrameCreated as a download finished (EZGD-SEGV-29A1AB)
            page.setUrl(QUrl("about:blank"))
        except RuntimeError:
            pass
    _RETIRED.append(page)
    while len(_RETIRED) > MAX_RETIRED_PAGES:
        old = _RETIRED.popleft()
        _LIVE_PAGES.discard(old)
        if shiboken6.isValid(old):
            old.deleteLater()


def _release_gl() -> None:
    """No OpenGL context current while pages are deleted. With GPU acceleration, deleting a page makes WebEngine's
    own context current to free the page's GPU resources and then restores whatever was current before; at exit
    that was the context of a window already closed (couch mode / the main window), restoring it failed and Qt
    aborted the app: "Failed to restore OpenGL context after clean-up." (EZGD-ABRT-F8E5FD, 2026-10-21)."""
    try:
        from PySide6.QtGui import QOpenGLContext
        ctx = QOpenGLContext.currentContext()
        if ctx is not None:
            ctx.doneCurrent()
    except Exception:
        pass


def shutdown() -> None:
    """Stop transfers and delete every page before the shared profile (Qt WebEngine aborts otherwise)."""
    global _PROFILE, _MANAGER, _INTERCEPTOR
    if not AVAILABLE or _PROFILE is None:
        return
    import shiboken6
    if _MANAGER is not None:
        _MANAGER.cancel_all()
        _MANAGER = None
    _RETIRED.clear()
    pages = list(_LIVE_PAGES) + [p for p in (_PAGES or ()) if p not in _LIVE_PAGES]
    _LIVE_PAGES.clear()
    _release_gl()
    for page in pages:
        if shiboken6.isValid(page):
            view = QWebEngineView.forPage(page)
            if view is not None and shiboken6.isValid(view):
                shiboken6.delete(view)
                _release_gl()
            shiboken6.delete(page)
            _release_gl()
    if shiboken6.isValid(_PROFILE):
        _PROFILE.setUrlRequestInterceptor(None)       # detach before anything is freed (IO thread may be in it)
        shiboken6.delete(_PROFILE)
    _PROFILE = None
    _INTERCEPTOR = None


def show_clickable(dlg: "BrowserDownloadDialog") -> None:
    """Opened from a modal dialog (the game page runs with exec()), a window that is not its child is blocked by Qt:
    clicks and its ✕ are dropped while the page goes on drawing — the browser looked half frozen (since 0.2.0; it
    is owned by the main window so that closing the game page does not stop its download). It becomes the modal
    window on top instead: the game page waits behind it and works again once the browser hides or closes — and
    is handed the focus then (see BrowserDownloadDialog._back_to_page)."""
    from PySide6.QtWidgets import QApplication
    modal = QApplication.activeModalWidget()
    if modal is not None:
        dlg.setWindowModality(Qt.ApplicationModal)
        dlg.opened_over = modal
    dlg.show()


def open_browser_download(actions, game, url: str, host_label: str, parent, app_id_role: str | None = None,
                          method_url: str | None = None):
    if not AVAILABLE:
        QMessageBox.information(parent, "In-app browser not installed",
                                "The in-app browser component (Qt WebEngine) is not part of this build. Use “Open "
                                "in browser” and then “Import downloaded file…”.")
        return None
    show_inside = getattr(parent, "show_browser", None)
    if show_inside is not None:                      # the game's window: hidden, not deleted, when it is closed
        dlg = BrowserDownloadDialog(actions, game, url, host_label, parent, method_url=method_url)
        dlg.setAttribute(Qt.WA_DeleteOnClose, False)
        dlg.embed()
        show_inside(dlg)
        return dlg
    # owned by the main window, not the game page: closing the game page must not stop the download
    dlg = BrowserDownloadDialog(actions, game, url, host_label, actions.parent() or parent, method_url=method_url)
    dlg.setAttribute(Qt.WA_DeleteOnClose, False)     # disposed explicitly once its downloads are done
    dlg.app_id_role = app_id_role                    # couch mode's browser: its own app (see OwnAppId)
    show_clickable(dlg)
    return dlg
