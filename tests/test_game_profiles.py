"""Per-game history, matching across titles, and narrow log-driven repairs."""
from pathlib import Path
import json

import pytest

from ezgd.library import (advanced, engine_repairs, environment_repair, game_profiles as profiles,
                          gameplay, proton_checks, saves, script_repair, trial_lab)
from test_release_fixes import core, install  # noqa: F401
from test_super_deep import entry, fake_trials  # noqa: F401


def test_cross_title_failure_signature_and_veto():
    def sig(text):
        return profiles.fingerprint("Unity", "no_start", {"text": text})
    key = sig("123 DXGI_ERROR_DEVICE_REMOVED at 0x234234234")
    assert key and key == sig("DXGI_ERROR_DEVICE_REMOVED at 0xabcdef00")
    assert key != sig("VK_ERROR_DEVICE_LOST")
    assert not sig("generic crash")
    now = dict(identity="current", symptom="no_start", engine="Unity", failure=key)
    option = "1"*64
    row = dict(game_profile=dict(now, identity="different"), trial_setup=option, confirmed_setup=True, player=True)
    assert profiles.preferences(now, [row, row]) == {option: 1}
    assert not profiles.preferences(dict(now, failure=None), [row])
    local = dict(row, game_profile=now)
    assert profiles.preferences(now, [local, row])[option] == 100
    assert profiles.preferences(now, [local, dict(local, observed_issues=["crash"]), row])[option] < 0
    assert not profiles.preferences(now, [dict(row, confirmed_setup=False)])


@pytest.mark.parametrize("engine,text,flag", [
    ("Unity", "GfxDeviceWorker deadlock", "-force-gfx-direct"),
    ("Unreal Engine", "Crash in RHIThread", "-norhithread"),
    ("Godot", "audio drivers: WASAPI, XAudio2\nWASAPI failed", "--audio-driver XAudio2")])
def test_engine_trials(entry, monkeypatch, engine, text, flag):
    entry.launch_args = ""
    monkeypatch.setattr(engine_repairs.diagnose, "engine_of", lambda _: engine)
    assert engine_repairs.specific(entry, text, "", [], None)[0]["overrides"]["launch_args"] == flag
    assert not engine_repairs.specific(entry, "started ok", "", [], None)


@pytest.mark.parametrize("path,code,exception,expected", [
    ("test.mjs", "return Number.parseInt(x)", "TypeError: Number.parseInt is not a function", "parseInt"),
    ("test.luau", "return string.gfind(x, y)", "attempt to call a nil value (field 'gfind')", "string.gmatch"),
    ("test.gd", "x = range_lerp(a,b,c,d,e)", "Function 'range_lerp()' not found", "remap"),
])
def test_log_directed_script_dialects(entry, path, code, exception, expected):
    (Path(entry.install_path) / path).write_text(code)
    assert script_repair.propose(entry, path, 1, exception).new == expected
    assert not script_repair.propose(entry, path, 1, "unrelated")


def test_gameplay_failures():
    watch = gameplay.Watch("test", "", advanced=True)
    watch.observe("Cutscene failed\nAutosave failed\nFailed to load map\nVK_ERROR_DEVICE_LOST", 22)
    assert watch.issues == {"video-playback", "save-write", "level-load", "device-lost"}
    assert gameplay.next_symptom(["level-load"]) == "loading"
    assert gameplay.next_symptom(["video-playback"]) == "black_screen"


def test_declared_mod_conflicts(entry):
    mods = ["Mods/a", "Mods/b"]
    for i, name in enumerate(mods):
        path = Path(entry.install_path) / name
        path.mkdir(parents=True)
        (path / "manifest.json").write_text(json.dumps({"id": path.name, "loadOrder": i,
            "conflicts": ["b"] if i == 0 else [], "loadAfter": ["b"] if i == 0 else []}))
    suspect, notes = trial_lab.dependencies(entry, mods)
    assert set(suspect) == set(mods)
    assert "Load b before a" in notes and any("conflict" in s for s in notes)
    before = profiles.inventory(entry, mods)
    (path / "manifest.json").write_text("{}")
    assert profiles.inventory(entry, mods)["mods"] != before["mods"]


async def test_runtime_and_save_safety(core, tmp_path):
    e, _ = install(core, tmp_path, {})
    prefix = core.library.prefix_dir(e.id)
    scan = proton_checks.scan(e, prefix, None, "Failed to load vcruntime140_1.dll\ndinput8.dll missing")
    assert proton_checks.runtimes(scan)["overrides"]["winetricks"] == ["vcrun2022"]
    assert not advanced.runtime_verbs([""])
    slot = saves.users_dir(prefix) / "steamuser/Documents/Game/one.sav"
    slot.parent.mkdir(parents=True)
    slot.write_bytes(b'{"saveVersion": 2}')
    core.library.backup_saves(e.id)
    slot.write_bytes(b'{"saveVersion": 3}')
    copies = environment_repair.save_candidates(core.library, e, None)
    assert "Earlier save format" in copies[0]["label"]
    slot.write_bytes(b'{"saveVersion": 4}')
    with pytest.raises(ValueError):
        environment_repair.save_candidates(core.library, e, None, recover=copies[0]["key"])
    assert slot.read_bytes() == b'{"saveVersion": 4}'


async def test_profile_persisted_with_menu_check(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {"Game/UnityPlayer.dll": b"engine"})
    fake_trials(core, monkeypatch, lambda *args: True)
    await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert core.fixing.repair_history(e.id)["recent"][-1]["game_profile"]["engine"] == "Unity"
