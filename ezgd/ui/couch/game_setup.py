"""Every step from a download to Play, one button at a time."""

from __future__ import annotations

import time
from typing import Callable

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPainterPath, QPen

from ezgd.ui import theme
from ezgd.ui.couch.game_state import (CHOOSE_PROGRAM, FIND_PROGRAM, INSTALL_IN_STEAM, PLAY, RUN_INSTALLER, UNPACK, Step,
                                      steps_to_play)
from ezgd.ui.couch.page import Item, Page


class GameSetupPage(Page):
    """A game that is not ready yet: every step to Play as a checklist, ticked off as it happens, and one button
    that does the next step (unpack, the repack's installer, the base game in Steam, the game's program, Play)."""

    def __init__(self, w, entry):
        super().__init__(w)
        self.id = entry.id
        self.focus = 0
        self.items: list[Item] = []
        self._sig = None
        self.auto_tried = False

    @property
    def e(self):
        return next((x for x in self.w.entries if x.id == self.id), None)

    def steps(self) -> tuple[list[Step], tuple[str, Callable[[], None]] | None]:
        """(every step, (the next button, what it does) or None)."""
        w, e = self.w, self.e
        if e is None:
            return [], None
        steps, nxt = steps_to_play(e, w.installing.extraction)
        if nxt is None:
            return steps, None
        do = {UNPACK: lambda: w.installing.extract(e), RUN_INSTALLER: lambda: w.installing.install_repack(e),
              INSTALL_IN_STEAM: lambda: w.installing.install_steam_base(e), FIND_PROGRAM: self._auto_program,
              CHOOSE_PROGRAM: lambda: w.installing.choose_executable(e), PLAY: lambda: w.playing.play(e)}
        return steps, (nxt[0], do[nxt[1]])

    def _auto_program(self) -> None:
        """The game's program: picked by the app when one clearly stands out, else the list to choose from."""
        e = self.e
        if e is None:
            return
        w = self.w

        def got(name) -> None:
            if name:
                w.toasts.show("Ready to play", f"{e.title} starts {name}.", "success")
            else:
                w.installing.choose_executable(e)
        w.menus.busy("Looking for the game's program…", e.title)
        w.bridge.call(w.bridge.core.library_call("auto_executable", e.id),
                      lambda name: (w.menus.close(), got(name)), lambda _err: (w.menus.close(), got(None)),
                      owner=w)

    def _build(self) -> None:
        e = self.e
        steps, nxt = self.steps()
        sig = (steps, nxt[0] if nxt else None)
        if sig == self._sig:
            return
        self._sig = sig
        items: list[Item] = []
        if nxt is not None:
            items.append(Item(nxt[0], nxt[1], "The next step" if not nxt[0].startswith("▶") else "", "primary"))
        elif any(s.state == "working" for s in steps):
            items.append(Item("Working on it…", None, "This page moves on by itself", "info"))
        if e is not None and e.status.value in ("extracted", "installed", "broken"):
            items.append(Item("Choose the program myself", lambda: self.w.installing.choose_executable(e),
                              "Pick which file Play starts"))
        if e is not None:
            items.append(Item("Game settings", lambda: self.w.open_game_settings(e),
                              "Proton, FPS limit, MangoHud, launch options"))
            items.append(Item("Fix problems", lambda: self.w.repairing.fix_game(e),
                              "If it does not start: finds out why and repairs it"))
            items.append(Item("Manage…", lambda: self.w.game_menu.open(e), "Everything else: saves, uninstall, …"))
        self.items = items
        self.focus = min(self.focus, max(0, len(items) - 1))
        if items and not items[self.focus].focusable:
            self.focus = self._first(items)

    # ------------------------------------------------------------ page
    def background(self) -> str | None:
        e = self.e
        return self.w.covers.hero_url(e) if e is not None else None

    def command(self, name: str) -> str | None:
        self._build()
        r = self._list_command(self.items, "focus", name)
        if r == "back":
            self.w.pop_page()
            return None
        return r

    def hit(self, idx: int, click: bool) -> None:
        if 0 <= idx < len(self.items) and self.items[idx].focusable:
            self.focus = idx
            if click and self.items[idx].action:
                self.items[idx].action()

    def paint(self, p: QPainter) -> None:
        w, e = self.w, self.e
        s, W, H = self.s, w.width(), w.height()
        if e is None:
            self.w.pop_page()
            return
        self._build()
        steps, _nxt = self.steps()
        y = self._heading(p, "Finish setup", e.title)
        top, bottom = y + 10 * s, H - 76 * s - 24 * s
        left = 72 * s
        col = min(760 * s, (W - 3 * left) * 0.5)
        # the checklist
        row = min(96 * s, (bottom - top) / max(1, len(steps)))
        for k, step in enumerate(steps):
            label_, state, note = step.name, step.state, step.note
            cy = top + k * row + row / 2
            d = min(44 * s, row * 0.55)
            c = QRectF(left, cy - d / 2, d, d)
            if k + 1 < len(steps):                              # the line to the next step
                p.setPen(QPen(QColor(255, 255, 255, 46), 3 * s))
                p.drawLine(c.center().x(), c.bottom() + 6 * s, c.center().x(), cy + row - d / 2 - 6 * s)
            color = {"done": theme.CURRENT.success, "now": theme.CURRENT.accent, "working": theme.CURRENT.accent,
                     "problem": theme.CURRENT.danger}.get(state)
            path = QPainterPath()
            path.addEllipse(c)
            if state == "done":
                p.fillPath(path, QColor(color))
                p.setPen(QPen(QColor("white"), 3.5 * s, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                p.drawPolyline([QPointF(c.left() + d * 0.28, c.top() + d * 0.52),
                                QPointF(c.left() + d * 0.44, c.top() + d * 0.68),
                                QPointF(c.left() + d * 0.74, c.top() + d * 0.34)])
            elif state in ("now", "working", "problem"):
                glow = QColor(color)
                glow.setAlpha(60)
                gp = QPainterPath()
                gp.addEllipse(c.adjusted(-6 * s, -6 * s, 6 * s, 6 * s))
                p.fillPath(gp, glow)
                p.setPen(QPen(QColor(color), 4 * s))
                p.drawEllipse(c.adjusted(2 * s, 2 * s, -2 * s, -2 * s))
                if state == "working":                          # a turning arc while it works
                    a = int(time.monotonic() * 360) % 360
                    p.setPen(QPen(QColor("white"), 4 * s, Qt.SolidLine, Qt.RoundCap))
                    p.drawArc(c.adjusted(2 * s, 2 * s, -2 * s, -2 * s), -a * 16, 90 * 16)
                    w.frames.schedule(40)
                elif state == "problem":
                    p.setPen(QColor("white"))
                    p.setFont(w._font(d * 0.55, 900))
                    p.drawText(c, Qt.AlignCenter, "!")
            else:
                p.setPen(QPen(QColor(255, 255, 255, 70), 3 * s))
                p.drawEllipse(c.adjusted(2 * s, 2 * s, -2 * s, -2 * s))
            tx = c.right() + 24 * s
            p.setFont(w._font(24 * s, 800))
            p.setPen(QColor("white") if state != "todo" else QColor(255, 255, 255, 120))
            fm = QFontMetrics(p.font())
            p.drawText(QRectF(tx, cy - 32 * s, col - (tx - left), 32 * s), Qt.AlignLeft | Qt.AlignBottom,
                       fm.elidedText(label_, Qt.ElideRight, int(col - (tx - left))))
            p.setFont(w._font(16 * s, 600))
            p.setPen(QColor(255, 255, 255, 160 if state != "todo" else 90))
            fm = QFontMetrics(p.font())
            p.drawText(QRectF(tx, cy + 2 * s, col - (tx - left), 26 * s), Qt.AlignLeft | Qt.AlignTop,
                       fm.elidedText(note, Qt.ElideMiddle, int(col - (tx - left))))
        # what to do
        rect = QRectF(left * 2 + col, top, W - left * 3 - col, bottom - top)
        self._list(p, self.items, self.focus, rect, "_su", focused=w.zone == "main" and w.overlay is None
                   and w.keyboard is None)
