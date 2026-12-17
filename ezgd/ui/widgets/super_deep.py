"""Shared setup controls and locked preview for Super Deep."""
from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen, QRadialGradient
from PySide6.QtWidgets import QFrame, QHBoxLayout, QProgressBar, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

from ezgd.ui import theme
from ezgd.ui.icons import icon
from ezgd.ui.widgets.common import button, card, chip, label, set_chip


STEPS = (
    ("search", "#68dafa", "Read the logs",
     "Check crash logs for missing files, mod conflicts and functions Proton can’t run."),
    ("wrench", "#b99cff", "Test repairs",
     "Try settings, Proton versions and script fixes on a temporary copy of the game."),
    ("gamepad", "#59dfb5", "Check gameplay",
     "Tests stop at the main menu. Diagnose checks 20 minutes of play on your next launch."),
)
INTRO = "For games that still crash or won’t start after a Deep check."
BRAIN_INFO = "The Brain uses symptoms and crash logs to decide which repairs to test first."
LOCAL = "It runs on this PC between tests and stops before the game starts."
INSTALLING = "Installing The Brain…"
CONFIRM = ("Super Deep may open and close game windows as it tests a temporary copy. "
           "It can apply settings, recover files and edit game scripts. It backs up scripts before editing. "
           "Recovered files and runtime installs can remain after undo.\n\n"
           "Tests stop at a detected menu. Diagnose checks 20 minutes of gameplay on your next launch. "
           "An immediate crash can undo the latest settings repair.")


def brain_size(total):
    return f"{total / 1e9:.2f} GB"


def package_label():
    from ezgd.library.brain import assets
    package = assets()
    if not package:
        return "Requires x64 Linux or Windows"
    return brain_size(sum(a.size for a in package)) + " download"


def transfer_text(state):
    total, done = state["total"], state["done"]
    return f"{done / 1e9:.2f} of {brain_size(total)}  ·  {int(100 * done / max(1, total))}%"


def brain_controls(state):
    """Use the same opt-in, pause and off actions in both interfaces."""
    from ezgd.library import script_repair
    if not script_repair.SUPER_DEEP_READY:
        if state["enabled"]:
            return "Super Deep is locked.", "Turn off The Brain", "off"
        return "Super Deep is locked.", "", ""
    if state["installing"]:
        return INSTALLING, "Pause installation", "off"
    if not state["supported"]:
        return "The Brain requires 64-bit x86 Linux or Windows.", "", ""
    if not state["installed"]:
        info = f"Setup downloads {brain_size(state['total'])} and turns on The Brain."
        return info, "Install what is needed for The Brain", "install"
    if state["enabled"]:
        return "You can turn it off during a check and turn it back on without downloading again.", "Turn off The Brain", "off"
    return "The Brain is installed. While it’s off, Super Deep uses its usual test order.", "Turn on The Brain", "on"


def brain_heading(layout):
    row = QHBoxLayout()
    row.setSpacing(9)
    mark = label()
    mark.setPixmap(icon("brain", "#bdaaff").pixmap(22, 22))
    row.addWidget(mark)
    row.addWidget(label("The Brain", "h2"))
    row.addStretch()
    status = chip("", theme.CURRENT.muted)
    row.addWidget(status)
    layout.addLayout(row)
    return status


class BrainPanel(QFrame):
    """Live package and ranking controls, also used standalone in Settings."""
    def __init__(self, bridge, run=None):
        super().__init__()
        self.bridge = bridge
        self.setObjectName("card")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 15, 18, 15)
        layout.setSpacing(8)
        self.status = brain_heading(layout)
        self.info = label("", wrap=True)
        self.note = label("", wrap=True)
        self.note.setTextFormat(Qt.PlainText)
        self.progress = QProgressBar()
        self.progress.setAccessibleName("The Brain installation")
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(8)
        layout.addWidget(label(BRAIN_INFO, wrap=True))
        layout.addWidget(label(LOCAL, "muted", wrap=True))
        for widget in (self.info, self.progress, self.note):
            widget.hide()
            layout.addWidget(widget)
        buttons = QHBoxLayout()
        buttons.addStretch()
        self.action = ""
        self.control = button("Checking installation…", on_click=lambda: self.request(self.action))
        self.control.setEnabled(False)
        buttons.addWidget(self.control)
        self.run = None
        self.installed = self.testing = False
        if run:
            self.run = button("Run Super Deep", "wrench", "primary", on_click=run)
            self.run.hide()
            buttons.addWidget(self.run)
        layout.addLayout(buttons)
        bridge.event.connect(self.event_received)
        self.request("status")

    def set_testing(self, value):
        self.testing = value
        if self.run:
            self.run.setEnabled(self.installed and not value)
            self.run.setVisible(self.installed and not value)

    def request(self, action):
        self.control.setEnabled(False)
        self.bridge.call(self.bridge.core.brain_control(action), self.show_status, self.failed, owner=self)

    def failed(self, error):
        self.note.setText(str(error))
        self.note.setStyleSheet(f"color: {theme.CURRENT.warning}")
        self.note.show()
        self.control.setEnabled(bool(self.action))

    def event_received(self, name, payload):
        if name == "brain":
            self.show_status(payload)

    def show_status(self, state):
        info, title, self.action = brain_controls(state)
        installing = state["installing"]
        self.installed = state["installed"] and not installing
        if installing:
            badge, color = transfer_text(state), "#74dafa"
        elif not state["supported"]:
            badge, color = "Unavailable", theme.CURRENT.warning
        elif not self.installed:
            badge, color = "Setup required", "#c0a8ff"
        elif state["enabled"]:
            badge, color = "On", "#59dfb5"
        else:
            badge, color = "Off", theme.CURRENT.muted
        set_chip(self.status, badge, color)
        self.info.setText(info)
        self.info.setVisible(bool(info))
        self.note.setStyleSheet("")
        self.note.setText(state["note"])
        self.note.setVisible(bool(state["note"]) and not self.installed)
        variant = "primary" if self.action == "install" else "secondary"
        if self.control.property("variant") != variant:
            self.control.setProperty("variant", variant)
            self.control.style().unpolish(self.control)
            self.control.style().polish(self.control)
        self.control.setText(title)
        self.control.setEnabled(bool(self.action))
        self.control.setVisible(bool(self.action))
        self.progress.setVisible(installing)
        self.progress.setValue(int(100 * state["done"] / max(1, state["total"])))
        self.set_testing(self.testing)


def paint_dial(p: QPainter, center: QPointF, scale: float, seconds: float, locked=True) -> None:
    """Orbiting lights and a floating lock or pulse symbol."""
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    p.translate(center)
    p.scale(scale, scale)
    accent = QColor(theme.CURRENT.accent).lighter(133)
    ice = QColor("#65e4fa")
    pulse = math.sin(seconds * math.tau / 4)
    glow = QRadialGradient(0, 0, 106 + 4 * pulse)
    glow.setColorAt(0, QColor(theme.CURRENT.accent))
    glow.setColorAt(1, Qt.transparent)
    p.setPen(Qt.NoPen)
    p.setOpacity(.34 + .05 * pulse)
    p.setBrush(glow)
    p.drawEllipse(QPointF(), 110, 110)

    # Fine circuit traces terminate just outside the dial.
    p.setBrush(Qt.NoBrush)
    for side in (-1, 1):
        p.save()
        p.scale(side, 1)
        for i in (-1, 0, 1):
            p.setOpacity(.32)
            p.setPen(QPen(accent, 1.3))
            y = i * 21
            p.drawPolyline([QPointF(100, y), QPointF(119, y), QPointF(137, y * 2),
                            QPointF(162 + i * 8, y * 2)])
            p.setOpacity(.72 + .24 * math.sin(seconds * math.pi + side * i))
            p.drawEllipse(QPointF(165 + i * 8, y * 2), 3, 3)
        p.restore()
    for i in range(48):
        p.rotate(7.5)
        major = i % 4 == 3
        p.setOpacity(.56 if major else .22)
        p.setPen(QPen(accent, 2 if major else 1))
        p.drawLine(QPointF(0, 86), QPointF(0, 94 if major else 90))

    for radius, color, speed in ((76, accent, 45), (62, ice, -90)):
        p.save()
        p.rotate(speed * (seconds % 8) + (32 if speed > 0 else 206))
        ring = QRectF(-radius, -radius, 2 * radius, 2 * radius)
        p.setOpacity(.17)
        p.setPen(QPen(color, 1.4))
        p.drawEllipse(ring)
        for i in range(16):
            p.setOpacity((16 - i) / 18)
            p.setPen(QPen(color, 2.6, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(ring, (i * 6 if speed > 0 else -i * 6) * 16, (6 if speed > 0 else -6) * 16)
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        for size, alpha in ((10, .12), (6, .35), (3.8, 1.0)):
            p.setOpacity(alpha)
            p.drawEllipse(QPointF(radius, 0), size, size)
        p.restore()

    p.setOpacity(1)
    p.translate(0, -3 * pulse)
    if not locked:
        p.setPen(QPen(ice, 5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPolyline([QPointF(x, y) for x, y in (
            (-35, 0), (-20, 0), (-10, -25), (4, 24), (16, -8), (22, 0), (35, 0))])
        p.restore()
        return
    p.setPen(QPen(QColor("#eff5ff"), 6))
    p.drawArc(QRectF(-16, -34, 32, 32), 0, 180 * 16)
    for x in (-16, 16):
        p.drawLine(QPointF(x, -18), QPointF(x, -6))
    face = QLinearGradient(-24, -12, 24, 34)
    face.setColorAt(0, QColor("#f1f6ff"))
    face.setColorAt(1, accent)
    p.setBrush(face)
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(QRectF(-28, -11, 56, 44), 10, 10)
    p.setBrush(QColor(theme.CURRENT.bg1))
    p.drawEllipse(QPointF(0, 8), 6, 6)
    p.setPen(QPen(QColor(theme.CURRENT.bg1), 5, Qt.SolidLine, Qt.RoundCap))
    p.drawLine(QPointF(0, 11), QPointF(0, 19))
    p.restore()


class DiagnosticBanner(QWidget):
    def __init__(self, reduce_motion, locked):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumHeight(154)
        self.locked = locked
        self.setAccessibleName("Super Deep locked" if locked else "Super Deep")
        self.reduce_motion = reduce_motion
        self.timer = QTimer(self, interval=33)
        self.timer.timeout.connect(self.update)

    def showEvent(self, event):
        super().showEvent(event)
        if not self.reduce_motion:
            self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            paint_banner(painter, QRectF(self.rect()), self.locked, time.monotonic() if self.timer.isActive() else 0)


_DOTS = [QPointF(x * 18, y * 18) for x in range(-15, 16) for y in range(-6, 7) if x*x + y*y > 28]


def paint_banner(p, rect, locked, seconds):
    """Shared circuit backdrop and instrument dial. Keep the left side clear for text."""
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    r = rect.adjusted(1, 1, -1, -1)
    path = QPainterPath()
    path.addRoundedRect(r, 16, 16)
    p.setClipPath(path)
    bg = QLinearGradient(r.topLeft(), r.bottomRight())
    bg.setColorAt(0, QColor("#262043"))
    bg.setColorAt(.55, QColor("#191c36"))
    bg.setColorAt(1, QColor("#10253a"))
    p.fillPath(path, bg)
    center = QPointF(r.left() + r.width() * .79, r.center().y())
    scale = min(r.width() / 860, r.height() / 216)
    p.save()
    p.translate(center)
    p.scale(scale, scale)
    p.setPen(QPen(QColor(178, 202, 255, 42), 2, Qt.SolidLine, Qt.RoundCap))
    p.drawPoints(_DOTS)
    p.restore()
    paint_dial(p, center, scale, seconds, locked)
    p.setClipping(False)
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(QColor(180, 161, 255, 58), 1.2))
    p.drawPath(path)
    p.restore()


def step_card(symbol, color, title, text):
    frame, column = card(margins=(16, 15, 16, 16), spacing=9)
    frame.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    mark = label()
    mark.setFixedSize(35, 35)
    mark.setAlignment(Qt.AlignCenter)
    mark.setPixmap(icon(symbol, color).pixmap(23, 23))
    mark.setStyleSheet(theme.chip_style(color) + "border-radius: 10px;")
    column.addWidget(mark)
    heading = label(title, wrap=True)
    heading.setStyleSheet("font-weight: 700; font-size: 12pt;")
    column.addWidget(heading)
    body = label(text, wrap=True)
    body.setStyleSheet("color: #b5bfd4;")
    column.addWidget(body)
    column.addStretch()
    return frame


class SuperDeepPage(QWidget):
    """The locked preview and the working tab use the same layout and explanation."""
    def __init__(self, back, reduce_motion, panel=None, stop=None):
        super().__init__()
        locked = panel is None
        self.setAccessibleName("Super Deep · Work in progress" if locked else "Super Deep")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 14, 0, 0)
        outer.setSpacing(12)
        self.scroll = scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        content = QWidget()
        scroll.setWidget(content)
        outer.addWidget(scroll)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)
        self.animation = DiagnosticBanner(reduce_motion, locked)
        layout.addWidget(self.animation, 1)
        banner = QHBoxLayout(self.animation)
        banner.setContentsMargins(26, 19, 20, 19)
        copy = QVBoxLayout()
        copy.setSpacing(6)
        copy.addStretch()
        self.badge = chip("Work in progress" if locked else "Advanced diagnosis", "#ccb5ff")
        copy.addWidget(self.badge)
        title = label("Super Deep")
        title.setStyleSheet("font-size: 25pt; font-weight: 800; color: white;")
        copy.addWidget(title)
        self.detail = label(INTRO, wrap=True)
        self.detail.setTextFormat(Qt.PlainText)
        self.detail.setStyleSheet("color: #d2d6ed; font-size: 11pt;")
        copy.addWidget(self.detail)
        self.progress = QProgressBar()
        self.progress.setAccessibleName("Super Deep test progress")
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(8)
        self.progress.hide()
        copy.addWidget(self.progress)
        copy.addStretch()
        banner.addLayout(copy, 56)
        banner.addStretch(44)
        self.animation.setMaximumHeight(228)
        layout.addWidget(label("How it works", "h2"))
        steps = QHBoxLayout()
        steps.setSpacing(12)
        for step in STEPS:
            steps.addWidget(step_card(*step), 1)
        layout.addLayout(steps)
        if locked:
            frame, column = card(margins=(18, 15, 18, 15), spacing=8)
            status = brain_heading(column)
            set_chip(status, package_label(), "#bfaaff")
            column.addWidget(label(BRAIN_INFO, wrap=True))
            column.addWidget(label("Super Deep requires a one-time setup. You can turn The Brain off at any time.",
                                   wrap=True))
            column.addWidget(label(LOCAL, "muted", wrap=True))
            layout.addWidget(frame)
        else:
            layout.addWidget(panel)
            self.script_reviews = QVBoxLayout()
            layout.addLayout(self.script_reviews)
        footer = QHBoxLayout()
        self.symptom = "Automatic diagnosis"
        self.hint = label("Quick, Standard and Deep are available now." if locked else self.symptom,
                          "muted", wrap=True)
        footer.addWidget(self.hint, 1)
        if not locked:
            self.stop = button("Stop testing", "close", "danger", on_click=stop)
            self.stop.hide()
            footer.addWidget(self.stop)
        self.back = button("Back to Diagnose", variant="primary" if locked else "ghost", on_click=back)
        footer.addWidget(self.back)
        outer.addLayout(footer)

    def set_testing(self, active):
        set_chip(self.badge, "Testing" if active else "Advanced diagnosis", "#68dafa" if active else "#ccb5ff")
        self.detail.setText("Preparing tests…" if active else INTRO)
        self.back.setText("View details" if active else "Back to Diagnose")
        self.stop.setVisible(active)
        self.stop.setEnabled(active)
        self.progress.setValue(0)
        self.progress.setVisible(active)
        self.hint.setText(self.symptom)
        if active:
            self.scroll.verticalScrollBar().setValue(0)

    def update_test(self, event, progress):
        set_chip(self.badge, event["step"], "#68dafa")
        text = " ".join((event.get("detail") or "Working…").split())
        self.detail.setText(text if len(text) <= 84 else text[:83] + "…")
        self.progress.setValue(progress)

    def show_result(self, verdict):
        status = verdict["status"]
        badge, text = {
            "trying": ("Awaiting gameplay", "Launch the game to check the repair during play."),
            "fixed": ("Test passed", "Play the game and let Diagnose know if the repair worked."),
            "changed": ("Changes applied", "Start the game to see if the problem is resolved."),
            "seen": ("Check complete", "Review the findings and next steps in Diagnose."),
            "cancelled": ("Stopped", "Review any changes completed before the test stopped."),
        }.get(status, ("No confirmed fix", "Review the test results and other options in Diagnose."))
        set_chip(self.badge, badge, "#59dfb5" if status == "fixed" else "#ccb5ff")
        self.detail.setText(text)
        self.back.setText("View results")
        analysis = verdict.get("analysis") or {}
        facts = []
        if "tests" in analysis:
            count = analysis["tests"]
            facts.append(f"{count} test" + ("" if count == 1 else "s"))
        if analysis.get("skipped_deep"):
            facts.append(f"Skipped repeats from Deep · {analysis['skipped_deep']}")
        if analysis.get("brain") or analysis.get("retry_reviews"):
            facts.append("Test ranking by The Brain")
        self.hint.setText("  ·  ".join(facts) or "See Diagnose for details.")
        self.scroll.verticalScrollBar().setValue(0)
