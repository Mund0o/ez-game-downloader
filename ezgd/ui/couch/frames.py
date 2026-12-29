"""When and how much is drawn: the steady pace, the glides, the finished layers, and the meter in the log."""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from typing import Callable, TYPE_CHECKING

from PySide6.QtCore import QPointF, QRect, QRectF, QTimer, Qt
from PySide6.QtGui import QImage, QPainter, QRegion

from ezgd.ui.couch.part import CouchPart
from ezgd.ui.couch.words import TABS

if TYPE_CHECKING:
    from ezgd.ui.couch.window import CouchWindow

log = logging.getLogger(__name__)


class Frames(CouchPart):
    GLIDE_TIME = 0.11                                    # seconds: how evenly a held direction slides (settles)
    GLIDE_KICK = 0.058                                   # … and a glide from rest starts this quick (the old start)
    LAYERS = 260                                         # finished bars, chip strips, titles, glows kept
    LAYER_BYTES = 160 << 20                              # … and at most this much of them (a 4K top bar is 3 MB)
    FOCUS_GROW = 0.17                                    # seconds the focused tile takes to grow

    def __init__(self, w: CouchWindow):
        super().__init__(w)
        self.dirty = True
        self.pump = QTimer(self.w)                           # steady frame rate (VRR screens: no flicker)
        self.pump.setTimerType(Qt.PreciseTimer)
        self.pump.timeout.connect(self._tick)
        self.focus_anim = 1.0
        self.layers: OrderedDict = OrderedDict()      # see _layer
        self.layer_bytes = 0
        self._areas: list[QRectF] = []                  # parts of the screen to repaint (see update_area)
        self._meter = {"paints": [], "partial": 0, "stalls": [], "delays": [], "asked": 0.0, "last_tick": 0.0,
                       "since": time.perf_counter()}
        self._later: dict[int, list[QRectF]] = {}
        self.frame_timer = QTimer(self.w)                 # a frame asked for in a while (see _schedule_frame)
        self.frame_timer.setSingleShot(True)
        self.frame_timer.setTimerType(Qt.PreciseTimer)
        self.frame_timer.timeout.connect(self.w.update)
        self._frame_due = 0.0
        self.frame_now = 0.0                             # when the frame being drawn started (the glides' clock)
        self._ease_at: dict = {}                         # glide → when it last moved (see ease)
        self.focus_t0: float | None = None              # the focus growing in since then (see _kick_focus)

    def drop_caches(self) -> None:
        self.layers.clear()
        self.layer_bytes = 0

    def shut(self) -> None:
        self.frame_timer.stop()
        self.pump.stop()

    @staticmethod
    def pace_ms(hz: float, gpu: bool) -> int:
        """The frame interval: the screen's rate halved until it is at most 75 Hz with the CPU drawing — at most
        144 Hz when the GPU draws (a frame there takes about a millisecond: a 240 Hz screen gets 120 frames, not
        60 — half the wait between a press and the screen, and smoother scrolling). Always a whole fraction of the
        screen's rate, so a VRR screen keeps one steady rate."""
        if not hz or hz < 30:
            hz = 60.0
        cap = 144.5 if gpu else 75.0
        while hz > cap:
            hz /= 2
        return max(6, round(1000 / hz))

    def set_pace(self, screen) -> None:
        """Frames go out at one steady rate (60 Hz, or the screen's own rate when that is a multiple). On a VRR /
        FreeSync / G-Sync screen the refresh rate follows the app's frames: uneven frames made it jump around —
        the flicker people saw."""
        if not self.actions.settings.get("couch_steady_frames", True):
            self.pump.stop()                           # switched off in Settings: frames only when something moves
            return
        self.pump.setInterval(self.pace_ms(float(screen.refreshRate()) if screen is not None else 60.0,
                                           self.w.gpu_paint))
        if not self.pump.isActive() and self.w.isVisible():
            self.pump.start()

    def update_area(self, r: QRectF, ms: int = 0) -> None:
        """Repaint only this part of the screen (a tile's picture fading in, the focus growing, loading dots) —
        a whole 4K frame for a small change made moving around stutter. ``ms``: a little later."""
        if ms:
            later = self._later.setdefault(ms, [])
            later.append(QRectF(r))
            if len(later) == 1:
                QTimer.singleShot(ms, self.w, lambda ms=ms: [self.update_area(x) for x in self._later.pop(ms, [])])
            return
        self._areas.append(QRectF(r))
        if not self.pump.isActive():
            self.w._request(r.toAlignedRect().adjusted(-2, -2, 2, 2))

    def _flush(self) -> None:
        if (self.dirty or self._areas) and not self._meter.get("asked") and self.w.isActiveWindow():
            # (the meter: how long until it is on screen — only while couch mode is in front: behind a game the
            # compositor stops drawing it, and the friend's log read "wait before painting p50 147828 ms")
            self._meter["asked"] = time.perf_counter()
        if self.dirty:
            self.dirty = False
            self._areas.clear()
            self.w._request()
        elif self._areas:
            region = QRegion()
            for r in self._areas:
                region += r.toAlignedRect().adjusted(-2, -2, 2, 2)
            self._areas.clear()
            self.w._request(region)
        else:
            return False
        return True

    def meter_frame(self, ms: float, partial: bool) -> None:
        m = self._meter
        m["paints"].append(ms)
        m["partial"] += partial
        if m.get("asked"):
            m["delays"].append((time.perf_counter() - m["asked"]) * 1000 - ms)
            m["asked"] = 0.0

    def _meter_tick(self) -> None:
        """How smooth couch mode really is on this screen: paint times and stalls of the event loop."""
        now = time.perf_counter()
        m = self._meter
        if m["last_tick"]:
            gap = (now - m["last_tick"]) * 1000
            if gap > 50:
                m["stalls"].append(gap)
        m["last_tick"] = now
        if now - m["since"] < 10 or not m["paints"]:
            if now - m["since"] >= 10:
                m["since"] = now
            return
        ps = sorted(m["paints"])
        pick = lambda q: ps[min(len(ps) - 1, int(q * len(ps)))]      # noqa: E731
        try:
            import resource
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
        except Exception:
            rss = 0
        ds = sorted(m["delays"]) or [0.0]
        dpick = lambda q: ds[min(len(ds) - 1, int(q * len(ds)))]      # noqa: E731
        log.info("couch frames (10 s, %s, %s): %d painted (%d partial), paint p50 %.1f / p90 %.1f / max %.1f ms; "
                 "wait before painting p50 %.1f / p90 %.1f ms; stalls over 50 ms: %d (worst %.0f ms); window %dx%d at "
                 "%.2f; memory peak %d MB",
                 type(self.w.current_page()).__name__ if self.w.current_page() else TABS[self.w.tab],
                 "GPU-drawn" if self.w.gpu_paint else "GPU" if getattr(self.w, "gpu", False) else "CPU", len(ps),
                 m["partial"], pick(0.5), pick(0.9), ps[-1],
                 dpick(0.5), dpick(0.9), len(m["stalls"]), max(m["stalls"] or [0]), self.w.width(), self.w.height(),
                 self.w.devicePixelRatioF(), rss)
        self._meter = {"paints": [], "partial": 0, "stalls": [], "delays": [], "asked": 0.0, "last_tick": now,
                       "since": now}

    def _tick(self) -> None:
        self._meter_tick()
        if not self.w.isVisible() or self.w.isMinimized():
            # out of sight (a game in front: couch mode minimizes itself) — it ticked 60–144 times a second for the
            # whole game, waking the processor for nothing; started again when couch mode is active (changeEvent)
            self.pump.stop()
            return
        if not self.w.isActiveWindow():
            self._flush()
            return
        if not self._flush():
            self.w._request(QRect(0, 0, 1, 1))            # nothing moved: a one-pixel frame keeps the rate steady

    def schedule(self, ms: int = 0) -> None:
        """Another frame. ``ms`` 0: the next one — a glide or a growing focus moves on every frame of the screen, at
        the frame pump's pace; else in ``ms``. A later request never pushes back an earlier one: one flag for all of
        them let the background's wait (255 ms after every move) swallow every glide's next frame — the Store's
        shelves moved one jump per press and stood still in between."""
        if ms <= 0:
            if self.pump.isActive() and self.w.gpu_paint:
                # straight from this frame: Qt delivers it on the compositor's next frame (the screen's refresh).
                # The pump's own timer (8 ms) beat against a 120 Hz screen (8.33 ms): every few dozen frames a
                # refresh got nothing new — a hitch several times a second while scrolling
                self.w._request()
                return
            if self.pump.isActive():
                self.dirty = True                      # (drawn by the CPU: at the pump's pace, at most 75 Hz)
                return
            ms = 16
        due = time.monotonic() + ms / 1000
        if self.frame_timer.isActive() and self._frame_due <= due:
            return
        self._frame_due = due
        self.frame_timer.start(ms)                     # (tied to this window: never runs after it closed)

    def ease(self, key, cur: float, target: float, smooth: float = GLIDE_TIME) -> float:
        """One frame of a glide (scrolling to the focus) from ``cur`` towards ``target``: a critically damped spring
        that keeps its speed when the target moves on (a held direction slides evenly), by the clock (the same at
        60, 120 or 144 frames a second, and with uneven frames). Before: a quarter of the remaining way per frame —
        fastest right after each press, so a held direction pulsed fast-slow-fast, and faster on a faster screen.
        A glide from rest starts at the old glide's speed (a single press answers at once: half a tile in ~33 ms);
        measured on a held direction (a tile every 110 ms, 120 frames a second) the speed now varies ±14 % instead of
        ±53 %. ``key`` names the glide. Asks for the next frame until it has arrived."""
        state = self._ease_at.get(key)
        vel = state[1] if state is not None else 0.0
        if self.w.reduce_motion or (abs(cur - target) < 0.6 and abs(vel) < 6.0):
            self._ease_at.pop(key, None)
            return target
        now = self.frame_now or time.perf_counter()
        if state is None or now - state[0] > 0.05:       # a new glide (or the first frame after a pause): one frame
            dt = (self.pump.interval() if self.pump.isActive() else 16) / 1000
            vel = (target - cur) / self.GLIDE_KICK
        else:
            dt = max(0.0005, now - state[0])
        omega = 2.0 / max(0.01, smooth)                  # (Game Programming Gems 4, "critically damped" smoothing)
        x = omega * dt
        k = 1.0 / (1.0 + x + 0.48 * x * x + 0.235 * x * x * x)
        change = cur - target
        temp = (vel + omega * change) * dt
        vel = (vel - omega * temp) * k
        cur = target + (change + temp) * k
        if (target - cur) * change > 0:                  # (never past the target)
            cur, vel = target, 0.0
        if abs(cur - target) < 0.6 and abs(vel) < 6.0:
            self._ease_at.pop(key, None)
            return target
        self._ease_at[key] = (now, vel)
        self.schedule()
        return cur

    def layer(self, key: tuple, w: float, h: float, draw: Callable[[QPainter], None]) -> tuple[QImage, list]:
        """Something that rarely changes (a bar, the filter chips, a tile's title) painted once into a transparent
        image at the screen's real pixels — frames then only copy it. At 4K a frame of text, rounded shapes and
        glows took longer than the screen's refresh: the Store stuttered. ``draw(p)`` paints at (0, 0); the hit
        areas it adds are kept with the image."""
        dpr = self.w.images.dpr()
        full = (key, max(1, round(w * dpr)), max(1, round(h * dpr)), dpr)
        done = self.layers.get(full)
        if done is not None:
            self.layers.move_to_end(full)
            return done
        img = QImage(full[1], full[2], QImage.Format_ARGB32_Premultiplied)
        img.setDevicePixelRatio(dpr)
        img.fill(Qt.transparent)
        saved, self.w._hit = self.w._hit, []
        p = QPainter(img)
        try:
            p.setRenderHint(QPainter.Antialiasing)
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            p.setRenderHint(QPainter.TextAntialiasing)
            draw(p)
            hits = self.w._hit
        finally:
            p.end()
            self.w._hit = saved
        self.layers[full] = (img, hits)
        self.layer_bytes += img.sizeInBytes()
        while len(self.layers) > 1 and (len(self.layers) > self.LAYERS or self.layer_bytes > self.LAYER_BYTES):
            _k, (old, _h) = self.layers.popitem(last=False)
            self.layer_bytes -= old.sizeInBytes()
        return img, hits

    def drop_layers(self, kind: str) -> None:
        for full in [k for k in self.layers if k[0][0] == kind]:
            self.layer_bytes -= self.layers.pop(full)[0].sizeInBytes()

    def blit(self, p: QPainter, x: float, y: float, key: tuple, w: float, h: float,
             draw: Callable[[QPainter], None], clip: QRectF | None = None) -> None:
        """Draw a cached layer (see ``_layer``) at (x, y) on whole device pixels, with its hit areas."""
        img, hits = self.layer(key, w, h, draw)
        dpr = img.devicePixelRatio()
        x, y = round(x * dpr) / dpr, round(y * dpr) / dpr
        p.drawImage(QPointF(x, y), img)
        for r, kind, idx in hits:
            r = r.translated(x, y)
            if clip is None or clip.intersects(r):
                self.w._hit.append((r, kind, idx))

    def kick_focus(self) -> None:
        """The focused tile grows in (by the clock, on every frame of the screen — Qt's own animation stepped at
        60 Hz on a 120/144 Hz screen)."""
        if self.w.reduce_motion:
            self.focus_anim, self.focus_t0 = 1.0, None
            return
        self.focus_t0 = time.perf_counter()
        self.focus_anim = 0.0
        self.w.update()

    def focus_step(self) -> None:
        """Start of a frame: how far the focus has grown."""
        if self.focus_t0 is None:
            return
        x = (self.frame_now - self.focus_t0) / self.FOCUS_GROW
        if x >= 1.0:
            self.focus_anim, self.focus_t0 = 1.0, None
        else:
            self.focus_anim = 1.0 - (1.0 - max(0.0, x)) ** 3          # (out-cubic)
