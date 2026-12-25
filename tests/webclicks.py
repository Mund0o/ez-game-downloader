"""Clicks into the in-app browser's page for tests: sent once, and only when the page can receive them.

Chromium drops mouse input until the page has been drawn and its window has the right size — under load that is some
time after ``loadFinished``, so a click sent right then was lost now and then."""

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication


def ask(qtbot, page, script: str, timeout: int = 10000):
    """What this script answers in the page."""
    got = []
    page.runJavaScript(script, 0, got.append)
    qtbot.waitUntil(lambda: bool(got), timeout=timeout)
    return got[0]


def page_ready(qtbot, view, page, timeout: int = 20000) -> None:
    """Wait until mouse input really arrives: harmless moves are sent until the page has seen one."""
    ask(qtbot, page, "window.__moved = 0; window.addEventListener('mousemove', function(){ window.__moved++; }, true); 1")
    n = [0]

    def seen() -> bool:
        n[0] += 1
        target = view.focusProxy() or view
        at = QPointF(3 + n[0] % 2, target.height() - 3)            # (QTest.mouseMove does not reach the page)
        QApplication.sendEvent(target, QMouseEvent(QEvent.MouseMove, at, target.mapToGlobal(at), Qt.NoButton,
                                                   Qt.NoButton, Qt.NoModifier))
        moved, height = str(ask(qtbot, page, "window.__moved + ',' + window.innerHeight * window.devicePixelRatio"))\
            .split(",")
        return int(moved) > 0 and abs(float(height) - target.height() * target.devicePixelRatioF()) <= 2
    qtbot.waitUntil(seen, timeout=timeout)


def click_element(qtbot, dlg, element_id: str) -> None:
    """One real mouse click (a user gesture) on an element of the browser window's current page."""
    page_ready(qtbot, dlg.view, dlg.current)
    x, y = (float(v) for v in str(ask(
        qtbot, dlg.current,
        f"(function(){{var r=document.getElementById('{element_id}').getBoundingClientRect();"
        f"return (r.left + r.width / 2) + ',' + (r.top + r.height / 2);}})()")).split(","))
    QTest.mouseClick(dlg.view.focusProxy() or dlg.view, Qt.LeftButton, Qt.NoModifier, QPoint(int(x), int(y)))
