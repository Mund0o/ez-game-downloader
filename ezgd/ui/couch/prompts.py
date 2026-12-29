"""The button prompts at the bottom, in the signs of the controller in use."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPainterPath, QPen

from ezgd.ui.couch.part import CouchPart
from ezgd.ui.couch.words import T_DOWNLOADS, T_HOME, T_LIBRARY, X_INDEX
# button prompts per controller family ("" = no controller: the keyboard)
PAD_LABELS = {
    "xbox": {"a": "A", "b": "B", "x": "Y", "lb": "LB", "rb": "RB", "lt": "LT", "rt": "RT", "start": "☰",
             "select": "⧉", "home": "Xbox"},
    "playstation": {"a": "✕", "b": "○", "x": "△", "lb": "L1", "rb": "R1", "lt": "L2", "rt": "R2", "start": "OPTIONS",
                    "select": "CREATE", "home": "PS"},
    "steam": {"a": "A", "b": "B", "x": "Y", "lb": "L1", "rb": "R1", "lt": "L2", "rt": "R2", "start": "☰",
              "select": "⧉", "home": "STEAM"},
    "nintendo": {"a": "B", "b": "A", "x": "X", "lb": "L", "rb": "R", "lt": "ZL", "rt": "ZR", "start": "+",
                 "select": "−", "home": "HOME"},
    "": {"a": "Enter", "b": "Esc", "x": "I", "lb": "⇧Tab", "rb": "Tab", "lt": "PgUp", "rt": "PgDn",
         "start": "Enter", "select": "/", "home": "Home"},
}
PAD_LABELS["generic"] = PAD_LABELS["xbox"]
FACE_COLORS = {                           # (background, letter) of the face buttons
    "xbox": {"a": ("#16a34a", "white"), "b": ("#dc2626", "white"), "x": ("#eab308", "#1a1300")},
    "steam": {"a": ("#2a2f3a", "white"), "b": ("#2a2f3a", "white"), "x": ("#2a2f3a", "white")},
    "nintendo": {"a": ("#2a2f3a", "white"), "b": ("#2a2f3a", "white"), "x": ("#2a2f3a", "white")},
}
FACE_COLORS["generic"] = FACE_COLORS["xbox"]
FAMILY_NAMES = {"xbox": "Xbox controller", "playstation": "PlayStation controller", "steam": "Steam controller",
                "nintendo": "Nintendo controller", "generic": "Controller"}


class Prompts(CouchPart):
    def usable_hints(self, hints: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """The prompts the controller in use can follow (a Steam controller sent as keys: only buttons with a key —
        a trigger that is a mouse click in Steam's layout gets no prompt)."""
        if self.w.pad_family != "steam":
            return hints
        ok = [self.w.pads.reachable(a) for a, _t in hints]
        return [h for i, h in enumerate(hints) if ok[i] and not          # (and ("lt", "") of a pair that went)
                (h[1] == "" and i + 1 < len(hints) and not ok[i + 1])]

    def labels(self, fam: str | None = None) -> dict[str, str]:
        """The button names of the controller in use (a Steam controller's from Steam's configuration)."""
        fam = self.w.pad_family if fam is None else fam
        labels = PAD_LABELS.get(fam, PAD_LABELS["generic"])
        if fam == "steam":
            labels = {**labels, **self.w.pads.steam_labels()}
        return labels

    def glyph(self, p: QPainter, x: float, y: float, action: str, text: str = "") -> float:
        """A button prompt for the controller in use (PlayStation symbols, Xbox/Steam letters, keyboard keys) and its
        meaning. Returns the x after it."""
        s = self.w._s()
        d = 32 * s
        fam = self.w.pad_family
        labels = self.labels()
        label = labels.get(action, action)
        face = action in ("a", "b", "x") and fam != ""
        if face:
            r = QRectF(x, y - d / 2, d, d)
            if fam == "playstation":
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(26, 29, 38))
                p.drawEllipse(r)
                p.setBrush(Qt.NoBrush)
                self._ps_symbol(p, r, action)
            else:
                bg, fg = FACE_COLORS.get(fam, FACE_COLORS["xbox"]).get(action, ("#475569", "white"))
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(bg))
                p.drawEllipse(r)
                p.setBrush(Qt.NoBrush)
                p.setPen(QColor(fg))
                p.setFont(self.w._font(15 * s, 800))
                p.drawText(r, Qt.AlignCenter, label)
            w = d
        elif action in ("lr", "ud", "dpad"):
            w = self._dpad(p, x, y, d, action)
        else:
            f = self.w._font(13.5 * s, 800)
            w = max(d * 1.25, QFontMetrics(f).horizontalAdvance(label) + 18 * s)
            r = QRectF(x, y - d / 2 + 2 * s, w, d - 4 * s)
            path = QPainterPath()
            radius = r.height() / 2 if action in ("lb", "rb", "lt", "rt") else 7 * s
            path.addRoundedRect(r, radius, radius)
            p.fillPath(path, QColor(71, 85, 105))
            p.setPen(QColor("white"))
            p.setFont(f)
            p.drawText(r, Qt.AlignCenter, label)
        if not text:
            return x + w + 8 * s
        p.setFont(self.w._font(18 * s, 600))
        p.setPen(QColor(255, 255, 255, 215))
        tw = QFontMetrics(p.font()).horizontalAdvance(text)
        p.drawText(QRectF(x + w + 10 * s, y - d / 2, tw + 4, d), Qt.AlignVCenter | Qt.AlignLeft, text)
        return x + w + 10 * s + tw + 34 * s

    def _ps_symbol(self, p: QPainter, r: QRectF, action: str) -> None:
        """✕ ○ △ drawn as shapes (fonts do not always have them), in PlayStation's colours."""
        s = self.w._s()
        c = r.center()
        k = r.width() * 0.22
        color = {"a": "#7ca3f0", "b": "#ff6b6b", "x": "#3ddc97"}.get(action, "white")
        pen = QPen(QColor(color), 2.6 * s)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        if action == "a":
            p.drawLine(QPointF(c.x() - k, c.y() - k), QPointF(c.x() + k, c.y() + k))
            p.drawLine(QPointF(c.x() + k, c.y() - k), QPointF(c.x() - k, c.y() + k))
        elif action == "b":
            p.drawEllipse(c, k * 1.1, k * 1.1)
        else:
            path = QPainterPath()
            path.moveTo(c.x(), c.y() - k * 1.15)
            path.lineTo(c.x() + k * 1.2, c.y() + k * 0.85)
            path.lineTo(c.x() - k * 1.2, c.y() + k * 0.85)
            path.closeSubpath()
            p.drawPath(path)

    def _dpad(self, p: QPainter, x: float, y: float, d: float, action: str) -> float:
        """A small d-pad with the directions that do something highlighted."""
        arm = d * 0.32
        c = QPointF(x + d / 2, y)
        on = {"lr": ("l", "r"), "ud": ("u", "d"), "dpad": ("l", "r", "u", "d")}[action]
        for dirn, (dx, dy) in {"l": (-1, 0), "r": (1, 0), "u": (0, -1), "d": (0, 1)}.items():
            rr = QRectF(c.x() + dx * arm - arm / 2, c.y() + dy * arm - arm / 2, arm, arm)
            p.fillRect(rr, QColor(255, 255, 255, 235) if dirn in on else QColor(255, 255, 255, 70))
        p.fillRect(QRectF(c.x() - arm / 2, c.y() - arm / 2, arm, arm), QColor(255, 255, 255, 120))
        return d

    def _bottom_hints(self) -> list[tuple[str, str]]:
        """The button prompts along the bottom: (action, meaning)."""
        if self.w.keyboard is not None:
            if not self.w.pad_family:                     # a real keyboard: letters type; Enter / Esc
                return [("start", self.w.keyboard.done_label), ("b", "Close")]
            return [("a", "Type"), ("b", "Backspace"), ("x", "Space"), ("start", self.w.keyboard.done_label)]
        if self.w.overlay is not None:
            return [] if self.w.overlay.busy else [("a", "Select"), ("b", "Back")]
        page = self.w.current_page()
        e = self.w._focused_entry()
        if self.w.zone == "top":
            out = [("a", "Leave couch mode" if self.w.top_index == X_INDEX else "Open"), ("b", "Back")]
        elif page is not None:
            out = list(page.hints())
        elif self.w.tab in (T_HOME, T_LIBRARY) and e is not None:
            if e.id in self.w.running:
                act = "Resume" if e.id in self.w.suspended else "Back to game"
            else:
                act = "Play" if self.w.ready(e) else "Finish setup"
            out = [("a", act if self.w.zone == "main" else "Select"), ("x", "Manage"), ("b", "Exit…")]
        elif self.w.tab == T_DOWNLOADS:
            out = ([("a", "Options"), ("x", "Pause / resume all")] if self.w.downloads_tab.rows() else []) + \
                [("b", "Exit…")]
        else:
            out = ([("a", "Go to the Store")] if self.w.tab in (T_HOME, T_LIBRARY) else []) + [("b", "Exit…")]
        return out + [("lb", ""), ("rb", "Tabs")]

    def paint(self, p: QPainter) -> None:
        s, W, H = self.w._s(), self.w.width(), self.w.height()
        h = 76 * s
        hints = self.usable_hints(self._bottom_hints())
        fam = self.w.pad_family
        names = self.w.pads.names()
        txt = (FAMILY_NAMES.get(fam, "Controller") + (f"  ·  {len(names)} connected" if len(names) > 1 else "")) \
            if names else "Steam controller (through Steam)" if fam == "steam" and self.w.pads.steam_as_keys() \
            else "Keyboard: arrows · Enter · Esc · Tab"
        key = ("bottom", W, round(s, 3), tuple(hints), fam, txt, tuple(self.labels().items()))
        self.w.frames.blit(p, 0, H - h, key, W, h, lambda q: self._draw_bottom(q, hints, txt))

    def _draw_bottom(self, p: QPainter, hints: list[tuple[str, str]], txt: str) -> None:
        s, W = self.w._s(), self.w.width()
        h = 76 * s
        top = 0.0
        p.fillRect(QRectF(0, top, W, h), QColor(0, 0, 0, 150))
        p.fillRect(QRectF(0, top, W, 1 * s), QColor(255, 255, 255, 30))
        y = top + h / 2
        x = 56 * s
        for action, text in hints:
            x = self.glyph(p, x, y, action, text)
        # right: the controller in use
        p.setFont(self.w._font(16 * s, 600))
        p.setPen(QColor(255, 255, 255, 150))
        room = W - x - 56 * s
        if room > 120 * s:
            p.drawText(QRectF(x, top, room, h), Qt.AlignVCenter | Qt.AlignRight,
                       QFontMetrics(p.font()).elidedText(txt, Qt.ElideRight, int(room)))
