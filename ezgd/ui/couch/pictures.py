"""Pictures loaded, scaled and rounded by worker threads, and kept while they are needed."""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from typing import TYPE_CHECKING

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, Signal
from PySide6.QtGui import QImage, QImageReader

from ezgd.ui import artwork, theme

if TYPE_CHECKING:
    from ezgd.ui.couch.window import CouchWindow

log = logging.getLogger(__name__)


class _ArtSignals(QObject):
    ready = Signal(object, object)         # job key, QImage | None


def image_size(data: bytes) -> tuple[int, int] | None:
    """A picture's size from its header (no decoding — that happens in the artwork helper)."""
    buf = QBuffer()
    buf.setData(QByteArray(data))
    if not buf.open(QIODevice.ReadOnly):
        return None
    reader = QImageReader(buf)
    size = reader.size()
    buf.close()
    return (size.width(), size.height()) if size.isValid() and size.width() > 0 and size.height() > 0 else None


class Images:
    """Artwork for couch mode, prepared off the GUI thread: pictures are decoded, scaled, given rounded corners and
    composed into whole backgrounds by a helper process (see artwork.py — in a thread, Qt's image calls froze the
    window), so moving the focus only ever draws finished images (made for the screen's real pixels — sharp at
    125 % / 150 % scaling). Until a picture is ready its place shows a placeholder; nothing waits for it."""

    LIMIT = 200                               # finished tiles kept (least recently used go first)
    TILE_BYTES = 192 << 20                    # … and at most this much of them (a 4K Store tile is about 1 MB)
    LAYERS = 3                                # finished full-screen backgrounds kept (on screen, fading out, next)
    RAW = 150                                 # downloaded originals kept (only needed to make tiles/backgrounds)
    CAPSULE_WAIT = 2.5                        # seconds a tile waits for Steam's cover before showing the site's
    FADE = 0.18

    def __init__(self, owner: "CouchWindow"):
        self.owner = owner
        self.raw: OrderedDict = OrderedDict()             # url → the downloaded (encoded) picture
        self.meta: dict[str, tuple[int, int] | None] = {}  # url → size of the picture (None: could not be loaded)
        self.asked: dict[str, float] = {}                 # url → when it was first wanted
        self.cache: OrderedDict = OrderedDict()
        self.cache_bytes = 0
        self.layers: OrderedDict = OrderedDict()
        self.born: dict = {}                              # key → when it became ready (fade-in)
        self.jobs: set = set()
        self.pending: set[str] = set()
        # not a child of the window: a job may finish after it closed
        self.sig = _ArtSignals()
        self.sig.ready.connect(self._ready)
        self.closed = False
        artwork.warm_up()

    frame_dpr = 0.0                       # set by the window for the frame being drawn (0: ask the window)

    def dpr(self) -> float:
        if self.frame_dpr:
            return self.frame_dpr
        try:
            return max(1.0, float(self.owner.devicePixelRatioF()))
        except Exception:
            return 1.0

    def shutdown(self) -> None:
        """The window goes: results that arrive later are dropped (the helper keeps running for next time)."""
        self.closed = True

    def clear(self) -> None:
        self.cache.clear()
        self.cache_bytes = 0
        self.layers.clear()

    def keep_only(self, urls: set[str]) -> None:
        """Let go of the pictures (tiles and downloaded originals) of everything not in ``urls`` — the games far
        from where you are; they come back from the disk cache when you scroll back."""
        for key in [k for k in self.cache if k[1] not in urls]:
            self.cache_bytes -= self.cache.pop(key).sizeInBytes()
            self.born.pop(key, None)
        for url in [u for u in self.raw if u not in urls]:
            del self.raw[url]

    # ------------------------------------------------------------ loading
    def get(self, url: str | None) -> bytes | None:
        """The downloaded picture (fetched when first asked for; None until it is here)."""
        if not url:
            return None
        data = self.raw.get(url)
        if data is not None:
            self.raw.move_to_end(url)
            return data
        if url in self.meta and self.meta[url] is None:
            return None                                 # could not be loaded: not asked again
        self.asked.setdefault(url, time.monotonic())
        if url not in self.pending and len(self.pending) < 16 and not self.closed:
            self.pending.add(url)
            b = self.owner.bridge
            b.call(b.core.cover(url), lambda data, u=url: self._fetched(u, data),
                   lambda _e, u=url: self._fetched(u, None), owner=self.owner)
        return None

    def _fetched(self, url: str, data: bytes | None) -> None:
        if self.closed:
            return
        self.pending.discard(url)
        size = image_size(data) if data else None
        self.meta[url] = size
        if size is not None:
            self.raw[url] = data
            while len(self.raw) > self.RAW:             # finished tiles stay; originals can be fetched again
                self.raw.popitem(last=False)
        self.owner.tiles.art_arrived(url)

    def _store(self, key: tuple) -> OrderedDict:
        return self.layers if key[0] == "layer" else self.cache

    def ready_since(self, key: tuple) -> float:
        return self.born.get(key, 0.0)

    def _job(self, key: tuple, job: tuple | None) -> QImage | None:
        """The finished image for ``key``, or None while the helper makes it (``job``: artwork.render's arguments
        — kind, source url, its data, the rest)."""
        store = self._store(key)
        pm = store.get(key)
        if pm is not None:
            store.move_to_end(key)
            return pm
        if job is None:
            return None
        if key not in self.jobs and not self.closed:
            self.jobs.add(key)
            try:
                fut = artwork.submit(*job)
            except Exception:
                log.exception("couch mode: preparing artwork failed")
                self.jobs.discard(key)
                return None

            def done(f, key=key) -> None:                 # runs on a pool thread: only make the QImage here
                try:
                    img = artwork.to_image(f.result())
                except Exception as exc:
                    artwork.broken(exc)
                    if not isinstance(exc, RuntimeError):
                        log.warning("couch mode: preparing artwork failed: %s", exc)
                    img = False                             # failed: may be tried again
                if not self.closed:
                    try:
                        self.sig.ready.emit(key, img)
                    except RuntimeError:                   # the app is going
                        pass
            fut.add_done_callback(done)
        return None

    def _ready(self, key: tuple, img) -> None:
        self.jobs.discard(key)
        if self.closed:
            return
        if img is None:                                 # the picture could not be decoded: use another one
            if key[0] in ("tile", "fill", "layer") and key[1]:
                self.meta[key[1]] = None
                self.raw.pop(key[1], None)
            self.owner.update()
            return
        if img is False or img.isNull():
            return
        img.setDevicePixelRatio(key[-1])       # kept as a QImage: drawn directly, no copy into a QPixmap
        store = self._store(key)
        tiles = store is self.cache
        if tiles:
            old_img = store.get(key)
            self.cache_bytes += img.sizeInBytes() - (old_img.sizeInBytes() if old_img is not None else 0)
        store[key] = img
        self.born[key] = time.monotonic()
        limit = self.LIMIT if tiles else self.LAYERS
        while len(store) > 1 and (len(store) > limit or (tiles and self.cache_bytes > self.TILE_BYTES)):
            old, gone = store.popitem(last=False)
            self.born.pop(old, None)
            if tiles:
                self.cache_bytes -= gone.sizeInBytes()
        if store is self.layers:
            self.owner.update()
        else:
            self.owner.tiles.art_arrived(key[1])

    # ------------------------------------------------------------ pictures
    def fill(self, url: str | None, w: int, h: int, top: bool = False, radius: float = 0.0) -> QImage | None:
        """The image scaled to cover w×h logical pixels (cropped around its centre)."""
        if not url or w <= 0 or h <= 0:
            return None
        dpr = self.dpr()
        pw, ph = max(1, round(w * dpr)), max(1, round(h * dpr))
        key = ("fill", url, pw, ph, top, round(radius, 1), dpr)
        done = self._job(key, None)
        if done is not None:
            return done
        data = self.get(url)
        if data is None:
            return None
        return self._job(key, ("fill", url, data, (pw, ph, top, radius * dpr)))

    def tile(self, capsule: str | None, cover: str | None, w: int, h: int, radius: float, dim: bool
             ) -> tuple[QImage | None, bool, tuple | None]:
        """A finished game tile: Steam's portrait capsule, or the site's cover shown whole over a blur of itself
        (never stretched or cut off). Returns (image, needs_title, key): covers that are not portrait get the title
        drawn over them; ``key`` tells when it became ready (for the fade-in).

        A tile shows one picture only — no cover-then-capsule swap: while Steam's cover is on its way (up to
        ``CAPSULE_WAIT`` seconds) the placeholder stays. ``capsule`` may be ``"wait:<key>"`` while the Steam App ID
        itself is still being looked up."""
        dpr = self.dpr()
        pw, ph = max(1, round(w * dpr)), max(1, round(h * dpr))
        now = time.monotonic()
        src = None
        if capsule:
            if capsule.startswith("wait:"):
                if now - self.asked.setdefault(capsule, now) < self.CAPSULE_WAIT:
                    return None, True, None
            else:
                m = self.meta.get(capsule, False)
                if m:
                    src = capsule
                elif m is False:                        # not loaded yet
                    self.get(capsule)
                    if now - self.asked.get(capsule, now) < self.CAPSULE_WAIT:
                        return None, True, None
        if src is None and cover:
            m = self.meta.get(cover, False)
            if m:
                src = cover
            elif m is False:
                self.get(cover)
                return None, True, None
        if src is None:
            return None, True, None
        mw, mh = self.meta[src]
        aspect = mw / max(1, mh)
        portrait = src == capsule or 0.55 <= aspect <= 0.8
        key = ("tile", src, pw, ph, round(radius, 1), dim, dpr)
        done = self._job(key, None)                     # finished already: no need for the original
        if done is not None:
            return done, not portrait, key
        data = self.get(src)
        if data is None:
            return None, True, None
        return self._job(key, ("tile", src, data, (pw, ph, radius * dpr, dim, portrait, dpr))), not portrait, key

    def layer(self, url: str | None, W: int, H: int, mode: str) -> QImage | None:
        """The whole page background (colours, glow, the artwork, shading) as one opaque image, so a frame starts
        with a single fast copy (see artwork.layer)."""
        dpr = self.dpr()
        PW, PH = max(1, round(W * dpr)), max(1, round(H * dpr))
        if url and self.meta.get(url, False) is None:
            url = None                                  # could not be loaded: a plain background
        key = ("layer", url, PW, PH, mode, theme.CURRENT.accent, dpr)
        done = self._job(key, None)
        if done is not None:
            return done
        data = self.get(url) if url else None
        if url and data is None:
            return None
        return self._job(key, ("layer", url, data, (PW, PH, mode, theme.CURRENT.bg0, theme.CURRENT.accent)))
