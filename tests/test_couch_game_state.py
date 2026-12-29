"""Couch mode's rules about a game's state: what it says about it, and the steps to Play. (No window needed.)"""

from types import SimpleNamespace

import pytest

from ezgd.ui.couch import game_state as gs


def _game(status="installed", exe="/g/game.exe", **setup):
    return SimpleNamespace(id=1, status=SimpleNamespace(value=status), executable=exe, setup=setup,
                           install_path="/g")


@pytest.mark.parametrize("game, words", [
    (_game(), "Ready to play"), (_game(exe=None), "Needs setup"), (_game("downloaded", None), "Not installed yet"),
    (_game("extracted", None), "Needs setup"), (_game("broken"), "Files missing"),
    (_game(exe=None, state="pending"), "Needs installing"), (_game(state="installing"), "Installer running"),
    (_game(state="waiting_steam"), "Waiting for Steam"),
    (_game("downloaded", None, state="waiting_parts"), "Waiting for its other parts")])
def test_a_games_state_in_words(game, words):
    assert gs.state_text(game, set(), set(), {}) == words
    assert gs.state_text(game, {1}, set(), {}) == "Playing now"
    assert gs.state_text(game, {1}, {1}, {}) == "Suspended"               # frozen from the quick menu: also running
    assert gs.state_text(game, set(), set(), {1: 0.42}) == "Installing 42%"
    assert gs.is_ready(game) is (words == "Ready to play")
    assert gs.explanation(words)


@pytest.mark.parametrize("game, unpacking, button", [
    (_game("downloaded", None), {}, gs.UNPACK), (_game("downloaded", None), {1: 0.5}, None),
    (_game("downloaded", None, state="waiting_parts"), {}, None),
    (_game(exe=None, state="pending"), {}, gs.RUN_INSTALLER), (_game(exe=None, state="installing"), {}, None),
    (_game(exe=None, state="waiting_steam"), {}, gs.INSTALL_IN_STEAM), (_game("broken"), {}, gs.CHOOSE_PROGRAM),
    (_game("extracted", None), {}, gs.FIND_PROGRAM), (_game(), {}, gs.PLAY)])
def test_one_button_for_the_next_step(game, unpacking, button):
    steps, nxt = gs.steps_to_play(game, unpacking)
    assert (nxt and nxt[1]) == button
    assert steps[0].name == "Download" and steps[-1].name == "Play"
    assert (steps[-1].state == "now") is (button == gs.PLAY)
    assert sum(s.state == "now" for s in steps) <= 1                      # never two things to do at once
    if nxt is None:
        assert any(s.state == "working" for s in steps)                   # nothing to press: something is going on
