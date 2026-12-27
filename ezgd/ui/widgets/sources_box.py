"""Home's list of game sites: which ones answer. A click opens the site."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout

from ezgd.ui import theme
from ezgd.ui.dialogs.misc import open_url
from ezgd.ui.icons import icon
from ezgd.ui.widgets.common import ElidedLabel, chip, clear_now, label, set_chip

STATE_TEXT = {"ok": "Online", "unavailable": "Not answering", "layout-changed": "Changed its pages", "error": "Error",
              "unknown": "Not looked at yet", "offline-cache": "Not answering"}
BAD = ("offline-cache", "unavailable", "layout-changed", "error")


def dot(color: str) -> QFrame:
    d = QFrame()
    d.setFixedSize(8, 8)
    d.setStyleSheet(f"background: {color}; border-radius: 4px; border: none;")
    return d


class _SourceRow(QFrame):
    def __init__(self, s: dict):
        super().__init__()
        self.url = s["homepage"]
        self.setObjectName("plain")
        self.setCursor(Qt.PointingHandCursor)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 4, 0, 4)
        lay.setSpacing(9)
        lay.addWidget(dot(theme.SOURCE_COLORS.get(s["id"], theme.CURRENT.accent)), 0, Qt.AlignVCenter)
        name = ElidedLabel(theme.SOURCE_NAMES.get(s["id"], s["name"]), parent=self)
        name.setStyleSheet("font-weight: 600;")
        lay.addWidget(name, 1)
        text = STATE_TEXT.get(s["status"], s["status"]) if s["enabled"] else "Switched off"
        if s["enabled"] and s["status"] == "ok":
            mark = QLabel()
            mark.setPixmap(icon("check", theme.CURRENT.success, 16).pixmap(16, 16))
            lay.addWidget(mark)
        else:
            t = label(text, "small")
            if s["enabled"] and s["status"] in BAD:
                t.setStyleSheet(f"color: {theme.CURRENT.warning};")
            lay.addWidget(t)
        self.setAccessibleName(f"{s['name']}: {text}")
        lines = [s["name"], s["description"], text]
        if s.get("message") and s["status"] != "ok":
            lines.append(s["message"])
        lines += [f"• {n}" for n in s.get("notes") or ()]
        self.setToolTip("\n".join([x for x in lines if x] + ["Click to open the site"]))

    def mouseReleaseEvent(self, e) -> None:                                      # noqa: N802
        if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()):
            open_url(self.url)


class SourcesBox(QFrame):
    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 14)
        lay.setSpacing(8)
        head = QHBoxLayout()
        head.addWidget(label("Sources", "h2"), 1)
        self.chip = chip("Checking…", theme.CURRENT.muted)
        head.addWidget(self.chip)
        lay.addLayout(head)
        self.list = QVBoxLayout()
        self.list.setSpacing(0)
        lay.addLayout(self.list)
        lay.addStretch(1)

    def show_sources(self, sources: list[dict]) -> None:
        clear_now(self.list)
        enabled = [s for s in sources if s["enabled"]]
        online = sum(1 for s in enabled if s["status"] == "ok")
        bad = any(s["status"] in BAD for s in enabled)
        if not enabled:
            set_chip(self.chip, "All switched off", theme.CURRENT.muted)
        elif online or bad:
            set_chip(self.chip, f"{online} of {len(enabled)} online", theme.CURRENT.warning if bad else theme.CURRENT.success)
        else:
            set_chip(self.chip, "Checking…", theme.CURRENT.muted)
        for s in sources:
            self.list.addWidget(_SourceRow(s))
