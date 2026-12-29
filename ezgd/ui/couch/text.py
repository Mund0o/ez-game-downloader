"""Small helpers for text on tiles and pages."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QFontMetrics, QTextLayout

from ezgd.ui import theme


def source_tags(group) -> list[tuple[str, str]]:
    """(site name, site colour) for every site that offers this game — shown on its tile."""
    seen: list[str] = []
    for g in group.entries:
        if g.source not in seen:
            seen.append(g.source)
    return [(theme.source_name(src), theme.SOURCE_COLORS.get(src, theme.CURRENT.accent)) for src in seen]


def wrap_lines(text: str, font: QFont, width: float, max_lines: int) -> list[str]:
    """``text`` broken into at most ``max_lines`` lines of ``width``; the last one ends with "…" when text is left
    over. Only the lines shown are laid out (a long Steam description measured word by word took half a second)."""
    layout = QTextLayout(text, font)
    layout.beginLayout()
    spans = []
    while len(spans) < max_lines:
        line = layout.createLine()
        if not line.isValid():
            break
        line.setLineWidth(width)
        spans.append((line.textStart(), line.textLength()))
    layout.endLayout()
    out = [text[a:a + n].rstrip() for a, n in spans]
    if spans and spans[-1][0] + spans[-1][1] < len(text):
        out[-1] = QFontMetrics(font).elidedText(text[spans[-1][0]:spans[-1][0] + spans[-1][1] + 200], Qt.ElideRight,
                                                int(width))
    return out
