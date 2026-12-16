"""Shared setup controls and locked preview for Super Deep."""
from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPen, QRadialGradient
from PySide6.QtWidgets import QProgressBar, QVBoxLayout, QWidget

from ezgd.ui import theme
from ezgd.ui.widgets.common import button, label


def brain_controls(state):
    """Use the same opt-in, pause and off actions in both interfaces."""
    from ezgd.library import script_repair
    if not script_repair.SUPER_DEEP_READY:
        if state["enabled"]:
            return "Super Deep is locked.", "Turn off The Brain", "off"
        return "Super Deep is locked.", "", ""
    if state["installing"]:
        return state["activity"], "Pause installation", "off"
    if not state["supported"]:
        return "The Brain requires 64-bit x86 Linux or Windows.", "", ""
    if not state["installed"]:
        size = state["total"] / 1e9
        info = (f"Super Deep needs both models and the local runtime. Installing downloads {size:.2f} GB "
                "and turns on The Brain. MiniLM matches symptoms. Qwen3 1.7B compares harder cases.")
        return info, "Install what is needed for The Brain", "install"
    if state["enabled"]:
        return ("The Brain runs locally between tests and stops before launch. "
                "Turning it off keeps your files and lets testing continue."), "Turn off The Brain", "off"
    return "Both models are installed. Super Deep will use its usual test order.", "Turn on The Brain", "on"


class BrainPanel(QWidget):
    def __init__(self, bridge, run=None):
        super().__init__()
        self.bridge = bridge
        layout = QVBoxLayout(self)
        layout.addWidget(label("The Brain", "h2"))
        self.info = label("", "muted", wrap=True)
        self.note = label("", "small", wrap=True)
        self.progress = QProgressBar()
        self.progress.hide()
        self.control = button("Checking installation…", on_click=lambda: self.request(self.action))
        self.action = ""
        self.control.setEnabled(False)
        for widget in (self.info, self.progress, self.note, self.control):
            layout.addWidget(widget)
        self.run = None
        self.installed = self.testing = False
        if run:
            self.run = button("Run Super Deep", "wrench", "primary", on_click=run)
            self.run.setEnabled(False)
            layout.addWidget(self.run)
            layout.addStretch()
        bridge.event.connect(self.event_received)
        self.request("status")

    def set_testing(self, value):
        self.testing = value
        if self.run:
            self.run.setEnabled(self.installed and not value)

    def request(self, action):
        self.control.setEnabled(False)
        self.bridge.call(self.bridge.core.brain_control(action), self.show_status, self.failed, owner=self)

    def failed(self, error):
        self.note.setText(str(error))
        self.control.setEnabled(bool(self.action))

    def event_received(self, name, payload):
        if name == "brain":
            self.show_status(payload)

    def show_status(self, state):
        info, title, self.action = brain_controls(state)
        self.info.setText(info)
        self.note.setText(state["note"])
        self.control.setText(title)
        self.control.setEnabled(bool(self.action))
        self.control.setVisible(bool(self.action))
        self.progress.setVisible(state["installing"])
        self.progress.setValue(int(100 * state["done"] / max(1, state["total"])))
        self.installed = state["installed"] and not state["installing"]
        self.set_testing(self.testing)


def paint_lock(p: QPainter, center: QPointF, scale: float, seconds: float) -> None:
    """Two orbiting lights, a breathing glow and a gently floating lock."""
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


class LockAnimation(QWidget):
    def __init__(self, reduce_motion):
        super().__init__()
        self.setFixedSize(380, 224)
        self.setAccessibleName("Super Deep locked")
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
            paint_lock(painter, QPointF(self.rect().center()), 1, time.monotonic() if self.timer.isActive() else 0)


class SuperDeepPreview(QWidget):
    def __init__(self, back, reduce_motion):
        super().__init__()
        self.setAccessibleName("Super Deep · Work in progress")
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.addStretch()
        self.animation = LockAnimation(reduce_motion)
        layout.addWidget(self.animation, 0, Qt.AlignHCenter)
        status = label("Work in progress")
        status.setStyleSheet(f"background: {theme.CURRENT.bg2}; color: {theme.CURRENT.text};"
                             f"border: 1px solid {theme.CURRENT.border}; border-radius: 14px;"
                             "padding: 5px 14px; font-weight: 600;")
        layout.addWidget(status, 0, Qt.AlignHCenter)
        title = label("Super Deep")
        title.setStyleSheet("font-size: 23pt; font-weight: 800;")
        layout.addWidget(title, 0, Qt.AlignHCenter)
        detail = label("Advanced Proton checks and script repairs are still in development.", "muted", wrap=True)
        detail.setAlignment(Qt.AlignCenter)
        layout.addWidget(detail)
        layout.addSpacing(12)
        layout.addWidget(button("Back to Diagnose", variant="ghost", on_click=back), 0, Qt.AlignHCenter)
        layout.addStretch()
