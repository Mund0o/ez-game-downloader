"""The Downloads tab: the queue's and the in-app browser's downloads in one list."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from PySide6.QtCore import QRectF, QTimer, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPainterPath, QPen

from ezgd.core.fsutil import format_bytes
from ezgd.ui import theme
from ezgd.ui.couch.part import CouchPart
from ezgd.ui.couch.words import T_DOWNLOADS

if TYPE_CHECKING:
    from ezgd.ui.couch.window import CouchWindow

log = logging.getLogger(__name__)


class DownloadsTab(CouchPart):
    def __init__(self, w: CouchWindow):
        super().__init__(w)
        self.opened_at: dict | None = None        # the tab was just opened: how long it took goes to the log
        self.downloads: list[dict] = []
        self.browser_downloads: list[dict] = []   # files the in-app browser is downloading (not in the core's list)
        self.summary: dict = {}
        self.poll = QTimer(self.w)
        self.poll.setInterval(1000)
        self.poll.timeout.connect(self._poll_downloads)
        self.poll.start()

    def shut(self) -> None:
        self.poll.stop()

    def _poll_downloads(self) -> None:
        if not self.w.isVisible() or self.w.isMinimized():
            return
        self._poll_browser()
        self.bridge.call(self.bridge.core.summary(), self._summary, owner=self.w)
        if self.w.tab == T_DOWNLOADS:
            self.bridge.call(self.bridge.core.downloads_snapshot(), self.listed, owner=self.w)

    def _browser_manager(self, start: bool = True):
        """The in-app browser's downloads. ``start`` False: only if the browser was used this run (looking must not
        start the web engine — 150–200 ms frozen)."""
        from ezgd.ui.dialogs import browser
        if not browser.AVAILABLE:
            return None
        return browser.manager(self.actions) if start else browser.existing_manager(self.actions)

    def _poll_browser(self) -> None:
        """Downloads of the in-app browser (most file hosts) live in the window, not in the core: without these the
        Downloads tab stayed empty while the desktop window listed them."""
        try:
            m = self._browser_manager(start=False)          # (never starts the web engine just to look)
            snaps = m.snapshots() if m is not None else []
        except RuntimeError:
            snaps = []
        order = {"downloading": 0, "queued": 1, "paused": 2, "failed": 3, "completed": 4, "cancelled": 5}
        snaps = [d for d in snaps if d.get("state") != "cancelled"]
        # (waiting ones in the order they will start; the others newest first)
        snaps.sort(key=lambda d: (order.get(d.get("state"), 9),
                                  int(d.get("id") or 0) * (1 if d.get("state") == "queued" else -1)))
        if snaps != self.browser_downloads:
            self.browser_downloads = snaps
            if self.w.tab == T_DOWNLOADS and not self.w.stack:
                self.w.index[T_DOWNLOADS] = max(0, min(self.w.index[T_DOWNLOADS], len(self.rows()) - 1))
                self.w.update()

    def _summary(self, s: dict) -> None:
        """Polled every second: a frame only when what it shows changed (it redrew the whole 4K screen every
        second while couch mode sat idle) — and then only the top bar, except on the Downloads tab."""
        if s == self.summary:
            return
        before = self.w.top_bar.status()
        self.summary = s
        if self.w.tab == T_DOWNLOADS and not self.w.stack:
            self.w.update()
        elif self.w.top_bar.status() != before:
            self.w.top_bar.repaint()

    def listed(self, items: list[dict]) -> None:
        order = {"downloading": 0, "metadata": 0, "checking": 1, "verifying": 1, "queued": 2, "paused": 3,
                 "failed": 4, "completed": 5, "cancelled": 6}
        items = [d for d in items if d.get("status") != "cancelled"]
        items.sort(key=lambda d: (order.get(d.get("status"), 9), -(d.get("updated_at") or 0)))
        self.downloads = items[:40]
        opening = self.opened_at
        if opening is not None and opening["data"] is None:
            opening["data"] = time.perf_counter() - opening["at"]
            opening["all"] = len(items)
        self.w.index[T_DOWNLOADS] = max(0, min(self.w.index[T_DOWNLOADS], len(self.rows()) - 1))
        self.w.update()

    def rows(self) -> list[tuple[str, object]]:
        installing = [e for e in self.w.entries if e.id in self.w.installing.extraction]
        going = ("downloading", "queued", "paused")
        live = [("browser", d) for d in self.browser_downloads if d.get("state") in going]
        done = [("browser", d) for d in self.browser_downloads if d.get("state") not in going]
        return [("install", e) for e in installing] + live + [("dl", d) for d in self.downloads] + done

    def row_menu(self, kind: str, d) -> None:
        if kind == "browser":
            self._browser_menu(d)
            return
        if kind == "install":
            info = self.w.installing.extraction_info.get(d.id) or {}
            rows = []
            if info.get("id") is not None:
                rows.append(("Cancel installing", lambda: self.bridge.call(
                    self.bridge.core.cancel_extraction(info["id"]),
                    lambda _r: (self.w.menus.close(), self.w.toasts.show("Installing cancelled", d.title)),
                    owner=self.w), "danger", "The archive is kept; install it again from the Library"))
            rows.append(("Close", self.w.menus.close, "ghost", ""))
            self.w.menus.menu(d.title, rows,
                              text=f"Installing — {int(self.w.installing.extraction.get(d.id, 0) * 100)}%")
            return
        st = d.get("status")
        tid = d.get("id")
        title = d.get("title") or d.get("filename") or "Download"
        cmd = self._download_command
        rows = []
        if st in ("downloading", "metadata", "checking", "verifying", "queued"):
            rows.append(("Pause", lambda: cmd("pause", tid, "Paused"), "ghost", ""))
        if st == "paused":
            rows.append(("Resume", lambda: cmd("resume", tid, "Resumed"), "primary", ""))
        if st == "failed":
            rows.append(("Try again", lambda: cmd("retry", tid, "Trying again"), "primary",
                         str(d.get("error") or "")[:100]))
        if st in ("completed",) and d.get("kind") == "torrent":
            rows.append(("Check the files", lambda: cmd("recheck", tid, "Checking the files"), "ghost",
                         "Re-downloads only damaged pieces"))
        if st not in ("completed", "failed", "cancelled"):
            rows.append(("Cancel download", lambda: self._confirm_cancel(tid, title), "danger", ""))
        if st in ("completed", "failed"):
            rows.append(("Remove from the list", lambda: cmd("remove", tid, "Removed"), "ghost",
                         "The downloaded files stay"))
        rows.append(("Close", self.w.menus.close, "ghost", ""))
        lines = [("Status", str(st or "").capitalize())]
        if d.get("error") and st == "failed":
            lines.append(("Error", str(d["error"])[:200]))
        self.w.menus.menu(title, rows, lines=lines)

    def _browser_menu(self, d: dict) -> None:
        m = self._browser_manager()
        did, st = d.get("id"), d.get("state")
        title = d.get("game") or d.get("name") or "Download"

        def do(fn, text: str) -> None:
            try:
                fn(did)
            except Exception as exc:                       # the transfer may have just ended
                self.w.menus.message("Could not do that", str(exc))
                return
            self.w.menus.close()
            self.w.toasts.show(text, title, "success")
            self._poll_browser()
        rows = []
        if m is not None:
            if st in ("downloading", "queued"):
                rows.append(("Pause", lambda: do(m.pause, "Paused"), "ghost", ""))
            if st == "paused":
                rows.append(("Resume", lambda: do(m.resume, "Resumed"), "primary", ""))
            if st in ("downloading", "queued", "paused"):
                rows.append(("Cancel download", lambda: self.w.menus.show(
                    f"Cancel {title}?", "The download stops. It has to be started again in the browser.",
                    [("Cancel download", lambda: do(m.cancel, "Download cancelled"), "danger"),
                     ("Keep downloading", self.w.menus.close, "ghost")], focus=1), "danger", ""))
            else:
                rows.append(("Remove from the list", lambda: do(m.remove, "Removed"), "ghost",
                             "The downloaded file stays"))
        rows.append(("Close", self.w.menus.close, "ghost", ""))
        lines = [("Status", self._browser_row_text(d)[1]), ("From", f"In-app browser — {d.get('host') or ''}"),
                 ("File", d.get("name") or "")]
        if st == "downloading":
            lines.append(("Note", "Browser downloads stop if the app is closed (torrents and Pixeldrain resume)."))
        if d.get("error"):
            lines.append(("Error", str(d["error"])[:200]))
        self.w.menus.menu(title, rows, lines=lines)

    def _download_command(self, command: str, tid: int, done_text: str) -> None:
        def ok(_r) -> None:
            self.w.menus.close()
            self.w.toasts.show(done_text, "", "success")
            self.bridge.call(self.bridge.core.downloads_snapshot(), self.listed, owner=self.w)
        self.bridge.call(self.bridge.core.download_command(command, tid), ok,
                         lambda err: self.w.menus.message("Could not do that", str(err)), owner=self.w)

    def _confirm_cancel(self, tid: int, title: str) -> None:
        self.w.menus.show(f"Cancel {title}?", "The download stops and what was downloaded so far is deleted.",
                          [("Cancel download", lambda: self._download_command("cancel", tid, "Download cancelled"),
                            "danger"), ("Keep downloading", self.w.menus.close, "ghost")], focus=1)

    def pause_or_resume_all(self) -> None:
        active = any(d.get("status") in ("downloading", "metadata", "queued", "checking") for d in self.downloads) \
            or any(d.get("state") in ("downloading", "queued") for d in self.browser_downloads)
        m = self._browser_manager()
        if m is not None:
            for d in self.browser_downloads:
                try:
                    if active and d.get("state") in ("downloading", "queued"):
                        m.pause(d["id"])
                    elif not active and d.get("state") == "paused":
                        m.resume(d["id"])
                except Exception:
                    log.exception("couch mode: pausing/resuming a browser download failed")
            self._poll_browser()
        coro = self.bridge.core.pause_all() if active else self.bridge.core.resume_all()
        self.bridge.call(coro,
                         lambda _r: (self.w.toasts.show("All downloads paused" if active else "Downloads resumed"),
                                     self.bridge.call(self.bridge.core.downloads_snapshot(), self.listed,
                                                      owner=self.w)), owner=self.w)

    def paint(self, p: QPainter) -> None:
        from ezgd.core.fsutil import format_bytes, format_speed
        s, W, H = self.w._s(), self.w.width(), self.w.height()
        left = 72 * s
        y = 96 * s + 8 * s
        p.setFont(self.w._font(34 * s, 900))
        p.setPen(QColor("white"))
        p.drawText(QRectF(left, y, W, 50 * s), Qt.AlignLeft | Qt.AlignVCenter, "Downloads")
        y += 70 * s
        rows = self.rows()
        if not rows:
            p.setFont(self.w._font(22 * s))
            p.setPen(QColor(255, 255, 255, 170))
            p.drawText(QRectF(left, y + 40 * s, W - 2 * left, 40 * s), Qt.AlignLeft | Qt.AlignVCenter,
                       "Nothing is downloading. Find a game in the Store tab — its progress shows here.")
            return
        row_h = 112 * s
        bottom = H - 76 * s - 10 * s
        sel = min(self.w.index[T_DOWNLOADS], len(rows) - 1)
        view = bottom - y
        target = getattr(self, "_dl_t", 0.0)
        if sel * row_h < target:
            target = sel * row_h
        elif sel * row_h + row_h - target > view:
            target = sel * row_h + row_h - view
        self._dl_t = max(0.0, target)
        cur = self._dl = self.w.frames.ease("downloads", getattr(self, "_dl", 0.0), self._dl_t)
        p.save()
        p.setClipRect(QRectF(0, y - 10 * s, W, bottom - y + 10 * s), Qt.IntersectClip)
        for k, (kind, d) in enumerate(rows):
            ry = y + k * row_h - cur
            if ry + row_h < y - 20 * s or ry > bottom:
                continue
            r = QRectF(left, ry, W - 2 * left, row_h - 14 * s)
            path = QPainterPath()
            path.addRoundedRect(r, 16 * s, 16 * s)
            focused = self.w.zone == "main" and k == sel and self.w.overlay is None
            p.fillPath(path, QColor(255, 255, 255, 40 if focused else 18))
            if focused:
                p.setBrush(Qt.NoBrush)
                p.setPen(QPen(QColor("white"), 2 * s))
                p.drawPath(path)
            if kind == "install":
                title, status, frac, extra = d.title, "Installing", self.w.installing.extraction.get(d.id, 0.0), ""
            elif kind == "browser":
                title, status, frac, extra = self._browser_row_text(d)
            else:
                title = d.get("title") or d.get("filename") or "Download"
                status = str(d.get("status") or "").capitalize()
                frac = float(d.get("progress") or 0)
                done, total = d.get("downloaded_bytes") or 0, d.get("total_bytes") or 0
                extra = f"{format_bytes(done)} of {format_bytes(total)}" if total else format_bytes(done)
                if d.get("status") == "downloading" and d.get("speed"):
                    extra += f"  ·  {format_speed(d['speed'])}"
                    if d.get("eta"):
                        m = int(d["eta"]) // 60
                        extra += f"  ·  {m // 60} h {m % 60} min left" if m >= 60 else f"  ·  {max(1, m)} min left"
                if d.get("status") == "failed" and d.get("error"):
                    extra = str(d["error"])
            p.setPen(QColor("white"))
            p.setFont(self.w._font(22 * s, 700))
            p.drawText(QRectF(r.left() + 24 * s, r.top() + 10 * s, r.width() * 0.6, 34 * s),
                       Qt.AlignLeft | Qt.AlignVCenter,
                       QFontMetrics(p.font()).elidedText(title, Qt.ElideRight, int(r.width() * 0.6)))
            p.setFont(self.w._font(17 * s, 600))
            p.setPen(QColor(255, 255, 255, 180))
            p.drawText(QRectF(r.left() + 24 * s, r.top() + 10 * s, r.width() - 48 * s, 34 * s),
                       Qt.AlignRight | Qt.AlignVCenter, f"{status}  ·  {frac * 100:.0f}%")
            p.drawText(QRectF(r.left() + 24 * s, r.top() + 44 * s, r.width() - 48 * s, 24 * s),
                       Qt.AlignLeft | Qt.AlignVCenter,
                       QFontMetrics(p.font()).elidedText(extra, Qt.ElideRight, int(r.width() - 48 * s)))
            bar = QRectF(r.left() + 24 * s, r.bottom() - 18 * s, r.width() - 48 * s, 8 * s)
            bp = QPainterPath()
            bp.addRoundedRect(bar, 4 * s, 4 * s)
            p.fillPath(bp, QColor(255, 255, 255, 35))
            if frac > 0:
                fp = QPainterPath()
                fp.addRoundedRect(QRectF(bar.left(), bar.top(), bar.width() * min(1.0, frac), bar.height()), 4 * s,
                                  4 * s)
                state = d.get("status") if kind == "dl" else d.get("state") if kind == "browser" else ""
                color = theme.CURRENT.success if state == "completed" else \
                    theme.CURRENT.danger if state == "failed" else theme.CURRENT.accent
                p.fillPath(fp, QColor(color))
            self.w._hit.append((r, "row", k))
        p.restore()

    @staticmethod
    def _browser_row_text(d: dict) -> tuple[str, str, float, str]:
        from ezgd.core.fsutil import format_bytes, format_speed
        title = d.get("game") or d.get("name") or "Download"
        st = d.get("state") or ""
        lib = d.get("library") or ""
        status = {"adding": "Adding to your Library", "added": "In your Library"}.get(
            lib, "Waiting for its turn" if st == "queued" else st.capitalize())
        if lib.startswith("failed"):
            status = "Could not add it to the Library"
        got, total = d.get("received") or 0, d.get("total") or 0
        frac = got / total if total else (1.0 if st == "completed" else 0.0)
        extra = f"{format_bytes(got)} of {format_bytes(total)}" if total else format_bytes(got)
        if d.get("note"):
            extra += f"  ·  {d['note']}"                # (its connection dropped: tried again by itself)
        elif st == "downloading" and d.get("speed"):
            extra += f"  ·  {format_speed(d['speed'])}"
            if d.get("eta"):
                m = int(d["eta"]) // 60
                extra += f"  ·  {m // 60} h {m % 60} min left" if m >= 60 else f"  ·  {max(1, m)} min left"
        extra += f"  ·  in-app browser ({d.get('host') or 'file host'})"
        if st == "failed" and d.get("error"):
            extra = str(d["error"])
        return title, status, frac, extra
