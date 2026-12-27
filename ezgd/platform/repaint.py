"""Ask a game's own window to draw itself again.

Some games draw only when something changes ("IT THINKS!", made with Bevy: at its quiet menu it draws nothing until
the mouse moves). To the frame meter that looked like a freeze. An X11 ``Expose`` event says "this window needs
painting": a game that is well draws a frame, one that hangs does not. It goes to that window alone — the pointer, the
keyboard and every other window notice nothing.

Spoken through libxcb, which reports a window that has just closed as an error to ignore (Xlib would end the app).
Without X11 (no display, no library) nothing happens."""

from __future__ import annotations

import ctypes as C
import logging
import os
import struct
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

EXPOSE, EXPOSURE_MASK = 12, 1 << 15
MAX_WINDOWS = 2000


class _Cookie(C.Structure):
    _fields_ = [("sequence", C.c_uint)]


class _Iterator(C.Structure):
    _fields_ = [("data", C.POINTER(C.c_uint32)), ("rem", C.c_int), ("index", C.c_int)]


class Repainter:
    """One connection to the display, for one test."""

    def __init__(self):
        self._c = None
        if not os.environ.get("DISPLAY"):
            return
        try:
            x = self._x = C.CDLL("libxcb.so.1")
            self._free = C.CDLL(None).free
        except (OSError, AttributeError):
            return
        self._free.argtypes = [C.c_void_p]
        for name, args, res in (
                ("xcb_connect", [C.c_char_p, C.POINTER(C.c_int)], C.c_void_p),
                ("xcb_connection_has_error", [C.c_void_p], C.c_int), ("xcb_disconnect", [C.c_void_p], None),
                ("xcb_get_setup", [C.c_void_p], C.c_void_p), ("xcb_setup_roots_iterator", [C.c_void_p], _Iterator),
                ("xcb_flush", [C.c_void_p], C.c_int),
                ("xcb_intern_atom", [C.c_void_p, C.c_uint8, C.c_uint16, C.c_char_p], _Cookie),
                ("xcb_intern_atom_reply", [C.c_void_p, _Cookie, C.c_void_p], C.c_void_p),
                ("xcb_query_tree", [C.c_void_p, C.c_uint32], _Cookie),
                ("xcb_query_tree_reply", [C.c_void_p, _Cookie, C.c_void_p], C.c_void_p),
                ("xcb_query_tree_children", [C.c_void_p], C.POINTER(C.c_uint32)),
                ("xcb_query_tree_children_length", [C.c_void_p], C.c_int),
                ("xcb_get_property", [C.c_void_p, C.c_uint8] + [C.c_uint32] * 5, _Cookie),
                ("xcb_get_property_reply", [C.c_void_p, _Cookie, C.c_void_p], C.c_void_p),
                ("xcb_get_property_value", [C.c_void_p], C.POINTER(C.c_uint32)),
                ("xcb_get_property_value_length", [C.c_void_p], C.c_int),
                ("xcb_send_event", [C.c_void_p, C.c_uint8, C.c_uint32, C.c_uint32, C.c_char_p], _Cookie)):
            fn = getattr(x, name)
            fn.argtypes, fn.restype = args, res
        c = x.xcb_connect(None, None)
        if x.xcb_connection_has_error(c):
            x.xcb_disconnect(c)
            return
        self._c = c
        self._root = x.xcb_setup_roots_iterator(x.xcb_get_setup(c)).data[0]
        r = x.xcb_intern_atom_reply(c, x.xcb_intern_atom(c, 0, 11, b"_NET_WM_PID"), None)
        self._pid_atom = C.cast(r, C.POINTER(C.c_uint32))[2] if r else 0
        self._free(r)

    def _children(self, window: int) -> list[int]:
        x = self._x
        r = x.xcb_query_tree_reply(self._c, x.xcb_query_tree(self._c, window), None)
        if not r:
            return []
        kids = x.xcb_query_tree_children(r)[:x.xcb_query_tree_children_length(r)]
        self._free(r)
        return list(kids)

    def _pid(self, window: int) -> int:
        x = self._x
        r = x.xcb_get_property_reply(self._c, x.xcb_get_property(self._c, 0, window, self._pid_atom, 0, 0, 1), None)
        pid = x.xcb_get_property_value(r)[0] if r and x.xcb_get_property_value_length(r) >= 4 else 0
        self._free(r)
        return pid

    def windows(self, pids: set[int]) -> list[int]:
        """The windows of these processes, and the windows inside them."""
        if self._c is None or not self._pid_atom or not pids:
            return []
        out, todo, looked = [], [(w, False) for w in self._children(self._root)], 0
        while todo and looked < MAX_WINDOWS:
            w, inside = todo.pop()
            looked += 1
            ours = inside or self._pid(w) in pids
            if ours:
                out.append(w)
            todo += [(k, ours) for k in self._children(w)]
        return out

    def ask(self, pids: set[int]) -> int:
        """"Paint yourself" to every window of these processes; how many were asked."""
        asked = self.windows(pids)
        for w in asked:
            event = struct.pack("=BxHIHHHHHxx", EXPOSE, 0, w, 0, 0, 0xFFFF, 0xFFFF, 0).ljust(32, b"\0")
            self._x.xcb_send_event(self._c, 0, w, EXPOSURE_MASK, event)
        if asked:
            self._x.xcb_flush(self._c)
        return len(asked)

    def close(self) -> None:
        if self._c is not None:
            self._x.xcb_disconnect(self._c)
            self._c = None


class QuietWatch:
    """Watches a test game's frame log (MangoHud's, written frame by frame) while it runs. A game that stops drawing is
    asked to paint. One that then draws at once is well, it only had nothing new to show: ``alive``.

    Only a quiet game is asked: "IT THINKS!" draws on for many seconds after one request, and asked all the time it
    looked like a game that presents one frozen picture over and over. Frames that come back only later (a long load
    that ended) are no answer. In a thread of its own: reading the game's screen can take the test seconds."""

    ANSWER = 1.0                                    # s: a frame this soon after being asked is the answer

    def __init__(self, folder: Path, start: float, every: float, quiet: float, last: float):
        """``start``: seconds before it is asked at all; ``last``: seconds after which this ends by itself."""
        self.folder, self.start, self.every, self.quiet, self.last = folder, start, every, quiet, last
        self.pids: set[int] = set()                 # the test's processes, kept up to date by the test
        self.answers = 0
        self._unanswered = False
        self._painter = Repainter()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="quiet-watch", daemon=True)
        self._thread.start()

    @property
    def alive(self) -> bool:
        """It answered, and left no later request unanswered."""
        return self.answers > 0 and not self._unanswered

    def _size(self) -> int:
        """The largest log is the game's (a launcher may write one too)."""
        try:
            return max((p.stat().st_size for p in self.folder.glob("*.csv")), default=0)
        except OSError:
            return 0

    def _run(self) -> None:
        began = drew = time.monotonic()
        first = asked = None                        # the first request of this quiet spell, and the latest
        size = 0
        try:
            while not self._stop.wait(0.2):
                now = time.monotonic()
                if now - began > self.last:
                    return
                new = self._size()
                if new != size:
                    if first is not None and now - first <= self.ANSWER:
                        self.answers += 1
                    size, drew, first, asked, self._unanswered = new, now, None, None, False
                elif now - began >= self.start and now - drew >= self.quiet and (
                        asked is None or now - asked >= self.every):
                    if self._painter.ask(set(self.pids)):
                        asked = now
                        first = now if first is None else first
                if first is not None and now - first > self.ANSWER:       # (one just sent, as the test ends: open)
                    self._unanswered = True
        except Exception:
            log.exception("quiet watch")
        finally:
            self._painter.close()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(5)
