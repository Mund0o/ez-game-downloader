"""Game cards fill their rows from edge to edge, at any window width."""

import pytest

from ezgd.catalog.models import Game, GameGroup
from ezgd.ui.widgets.game_grid import GAP, card_rect
from test_ui import ui                                           # noqa: F401


@pytest.mark.parametrize("size", ["compact", "comfortable", "large"])
def test_rows_are_filled_at_every_width(ui, qtbot, size):  # noqa: F811
    win, *_ = ui
    from ezgd.ui.widgets.game_grid import FullGrid, GameGridView
    games = [Game("steamrip", str(i), f"Game {i}", f"https://steamrip.com/{i}/") for i in range(30)]
    for grid in (GameGridView(win.actions.covers), FullGrid(win.actions.covers, win.actions.wishes)):
        qtbot.addWidget(grid)
        grid.set_groups([GameGroup(g.dedup_key, [g]) for g in games])
        grid.set_card_size(size)
        for width in (640, 893, 901, 1100, 1207, 1433, 1660):
            grid.resize(width, 500)
            grid.show()
            qtbot.wait(20)
            boxes = [grid.visualRect(grid.model_.index(i)) for i in range(30)]
            row = [b for b in boxes if b.top() == boxes[0].top()]
            end = card_rect(row[-1]).right()
            free = grid.width() - end
            assert 0 <= free < len(row) + GAP + 20 or grid.delegate.fill_width >= grid.delegate.card_width * 1.44, \
                (type(grid).__name__, width, len(row), free)


@pytest.mark.parametrize("said, shown", [
    ("from 117.9 GB [Selective Download]", "117.9 GB"), ("8.5/9.2 GB", "8.5/9.2 GB"), ("700 MB", "700 MB"),
    ("12,5 GB", "12,5 GB"), ("see the notes on the game's page", ""), ("", "")])
def test_only_the_size_itself_is_on_a_card(said, shown):
    from ezgd.ui.widgets.game_card import size_text
    assert size_text(GameGroup("x", [Game("fitgirl", "1", "X", "https://x.test/1", size_text=said or None)])) == shown


def test_a_picture_draws_only_its_own_cards_again(ui, qtbot, monkeypatch):  # noqa: F811
    win, *_ = ui
    from ezgd.ui.widgets.game_grid import GameGridView
    grid = GameGridView(win.actions.covers)
    qtbot.addWidget(grid)
    games = [Game("steamrip", str(i), f"Game {i}", f"https://steamrip.com/{i}/", cover_url=f"https://x.test/{i}.jpg")
             for i in range(200)]
    grid.resize(900, 500)
    grid.set_groups([GameGroup(g.dedup_key, [g]) for g in games])
    grid.show()
    qtbot.wait(700)                                                                    # (the ratings are in)
    drawn = []
    real = grid.delegate.painter.card
    monkeypatch.setattr(grid.delegate.painter, "card", lambda g, *a: (drawn.append(g.title), real(g, *a))[1])
    grid._picture_ready("https://x.test/1.jpg")
    grid._picture_ready("https://x.test/190.jpg")                                      # far below
    grid._picture_ready("https://x.test/none.jpg")
    qtbot.wait(100)
    assert drawn == ["Game 1"]


def test_wrapping_rows_are_measured_again_when_something_changes(qtbot):
    from PySide6.QtWidgets import QPushButton, QWidget
    from ezgd.ui.widgets.common import FlowLayout
    w = QWidget()
    qtbot.addWidget(w)
    lay = FlowLayout(w)
    for _ in range(6):
        lay.addWidget(QPushButton("Button"))
    w.resize(200, 400)
    w.show()
    tall = lay.heightForWidth(200)
    for i in range(5):
        lay.itemAt(i).widget().hide()
    qtbot.waitUntil(lambda: lay.heightForWidth(200) < tall, timeout=2000)
    one = lay.heightForWidth(200)
    for i in range(5):
        lay.itemAt(i).widget().show()
    qtbot.waitUntil(lambda: lay.heightForWidth(200) == tall > one, timeout=2000)
