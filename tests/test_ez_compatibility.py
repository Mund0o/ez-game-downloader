"""EZ-Proton profiles, failure attribution, protected games and launch isolation."""
import base64
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ezgd.core import release_keys
from ezgd.library import anticheat, ez_updates, ez_trials, script_repair, trial_lab
from ezgd.library.diagnose import r_anticheat
from ezgd.library.super_deep import safe_args
from ezgd.platform import ez_proton
from ezgd.platform.ez_profiles import OPTIONS
from test_release_fixes import core, install  # noqa: F401
from test_super_deep import fake_trials
from test_proton_launch import fake_steam, protons  # noqa: F401


@pytest.mark.parametrize("line", [
    "Loaded EasyAntiCheat_EOS.dll", "BattlEye service started", "EasyAntiCheat initialized successfully",
    "EAC error code: 0", "No errors in BEService", "EAC failed to initialize\nEAC initialized",
    "EasyAntiCheat detected\nDXGI_ERROR_DEVICE_REMOVED", "BattlEye checked for updates",
])
def test_presence_is_not_a_blocker(line):
    assert not r_anticheat(SimpleNamespace(everything=line))


@pytest.mark.parametrize("line,category", [
    ("BattlEye failed to initialize service", "runtime"),
    ("Easy Anti-Cheat runtime not installed", "runtime"),
    ("EAC login failed", "authentication"),
    ("EAC failed to connect to server", "authentication"),
    ("EasyAntiCheat: Linux is not supported", "unsupported"),
    ("BattlEye: unsupported operating system", "unsupported"),
    ("EAC error code: 30005", "failure"),
])
def test_protected_game_guidance(line, category):
    result, = r_anticheat(SimpleNamespace(everything=line))
    assert result.key == "anticheat:" + category and not result.fix
    assert "removed" not in result.explanation and "offline mode" not in result.explanation
    assert "offline mode" in anticheat.advice(anticheat.classify(line + "\nChoose offline mode"))


async def test_protected_game_stops_before_trials(core, tmp_path, monkeypatch):
    entry, _ = install(core, tmp_path, {})
    calls = fake_trials(core, monkeypatch, lambda *_: pytest.fail("Unexpected trial"))
    async def diagnosis(*args, **kw):
        return dict(summary="restriction", findings=[dict(key="anticheat:unsupported",
                    title="Platform restriction", explanation="Check support.", confidence=.98)])
    monkeypatch.setattr(core.fixing, "diagnose_game", diagnosis)
    for mode in ("quick", "standard", "deep", "super_deep"):
        answer = await core.fixing.fix_my_game(entry.id, mode=mode)
        assert answer["status"] == "not_fixed" and answer["protected"] and not answer["applied"]
    assert not calls


@pytest.mark.parametrize("key,line", [
    ("media", "winegstreamer: plugin scanner failed"), ("video", "video.foz missing"),
    ("dxvk", "dxvk shader cache corrupt"), ("vkd3d", "vkd3d pipeline library invalid"),
    ("sdr", "HDR unsupported"), ("cpu", "too many logical processors"),
    ("heap", "use-after-free"), ("zero", "uninitialized memory read"),
    ("large", "32-bit address space exhausted"), ("ntsync", "ntsync failed"),
    ("server", "fsync deadlock"), ("drive", "PathTooLongException"),
    ("webview", "msedgewebview2 gpu process crashed"), ("audio", "XAudio2 buffer underrun"),
    ("legacy", "D7VK device lost"), ("midi", "midi synth timeout"), ("pad", "controller disconnected"),
])
def test_ez_evidence(key, line):
    entry = SimpleNamespace(launch_args="", executable="game.exe")
    assert not ez_trials.choices(entry, line, {}, None)
    assert not ez_trials.choices(entry, "game crashed", {ez_proton.NAME}, None)
    choices = ez_trials.choices(entry, line, {ez_proton.NAME}, None)
    assert choices[0]["overrides"] == dict(proton_version=ez_proton.NAME,
                                          launch_args=f"EZ_PROTON_FIX={key} %command%")
    assert safe_args(choices[0]["overrides"]["launch_args"])
    assert key in OPTIONS


def test_security_and_regressions():
    assert not safe_args("EZ_PROTON_FIX=unknown %command%")
    assert not safe_args("PROTON_REMOTE_DEBUG_CMD=evil %command%")
    good, bad = dict(outcome="ran", picture="menu"), dict(outcome="crashed")
    cases = [("GE-Proton11-18", good), ("EZ-Proton-11-19-r2", bad), ("Proton 11.0", bad)]
    assert not trial_lab.regression(cases)
    cases.append(("EZ-Proton-11-19-r1", good))
    assert trial_lab.regression(cases) == [("EZ-Proton-11-19-r1", "EZ-Proton-11-19-r2")]
    assert not trial_lab.regression(cases + [("EZ-Proton-11-19-r2", good)])
    assert script_repair.SUPER_DEEP_READY


def test_signed_profile_rollback(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    private = Ed25519PrivateKey.generate()
    key = base64.b64encode(private.public_key().public_bytes_raw()).decode()
    monkeypatch.setattr(release_keys, "PUBLIC_KEYS", (key,))
    exe = tmp_path / "Game.exe"
    exe.write_bytes(b"game 1")
    game = "51/" + hashlib.sha256(exe.read_bytes()).hexdigest()
    file = tmp_path / ez_updates.ASSET

    def signed(version, profile):
        raw = json.dumps(dict(runner=ez_proton.NAME, games={game: profile}, revision=version)).encode()
        file.write_bytes(raw)
        message = release_keys.message(file.name, str(version), hashlib.sha256(raw).hexdigest())
        file.with_name(file.name + ".sig").write_bytes(base64.b64encode(private.sign(message)))

    signed(1, "media")
    assert ez_updates.install(tmp_path, file) == 1
    with pytest.raises(ValueError):
        ez_updates.install(tmp_path, file)
    assert not ez_updates.match(tmp_path, 52, exe)
    assert ez_updates.match(tmp_path, 51, exe)["profile"] == "media"
    signed(2, "heap")
    file.write_bytes(file.read_bytes() + b" ")
    with pytest.raises(ValueError):
        ez_updates.install(tmp_path, file)
    signed(2, "PROTON_REMOTE_DEBUG_CMD")
    with pytest.raises(ValueError):
        ez_updates.install(tmp_path, file)
    signed(2, "heap")
    ez_updates.install(tmp_path, file)
    applied = ez_updates.match(tmp_path, 51, exe)
    assert applied["profile"] == "heap"
    assert ez_updates.rollback(tmp_path, applied)
    assert not ez_updates.rollback(tmp_path, applied)
    assert ez_updates.match(tmp_path, 51, exe)["profile"] == "media"
    signed(3, "heap")
    ez_updates.install(tmp_path, file)
    assert ez_updates.rollback(tmp_path, ez_updates.match(tmp_path, 51, exe))
    assert not ez_updates.match(tmp_path, 51, exe)
    exe.write_bytes(b"game 2")
    assert not ez_updates.match(tmp_path, 51, exe)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux runner")
async def test_profile_reaches_only_selected_runner(core, tmp_path, monkeypatch, fake_steam):
    root, _ = fake_steam
    tools = root / "compatibilitytools.d"
    (tools / "GE-Proton10-1").rename(tools / ez_proton.NAME)
    runners = list(protons(root).values())
    lib = core.library
    monkeypatch.setattr(lib, "steam_root", lambda: root)
    monkeypatch.setattr(lib, "protons", lambda: runners)
    e, _ = install(core, tmp_path, {})
    def match(data, app_id, exe):
        assert app_id == e.steam_app_id and Path(exe) == Path(e.executable)
        return dict(profile="audio", revision=4)
    monkeypatch.setattr(ez_updates, "match", match)
    cfg = dict(proton_version=ez_proton.NAME)
    plan = lib.launch_plan(e.id, cfg)
    assert plan.env["EZ_PROTON_FIX"] == "audio" and plan.ez_profile["revision"] == 4
    assert plan.env["PYTHONDONTWRITEBYTECODE"] == "1"
    explicit = lib.launch_plan(e.id, dict(cfg, launch_args="EZ_PROTON_FIX=off %command%"))
    assert "EZ_PROTON_FIX=off" in explicit.shell_script and not explicit.ez_profile
    assert "EZ_PROTON_FIX" not in explicit.env
    assert "EZ_PROTON_FIX" not in lib.launch_plan(e.id, dict(proton_version="Proton 11.0")).env


@pytest.mark.parametrize("marker,log,engine,error", [
    ("CrySystem.dll", "Game.log", "CryEngine", "D3D11 device creation failed"),
    ("re_chunk_000.pak", "re2_framework_log.txt", "RE Engine", "D3D12 ray tracing unsupported"),
])
async def test_engine_fallback(core, tmp_path, marker, log, engine, error):
    from ezgd.library import diagnose, engine_repairs
    entry, _ = install(core, tmp_path, {"Game/" + marker: b"", "Game/" + log: error.encode()})
    exe = Path(entry.executable)
    assert diagnose.engine_of(exe) == engine
    assert error in diagnose.engine_logs(exe, tmp_path, engine)[1]
    assert not engine_repairs.specific(entry, "", "crash", [], None)
    assert engine_repairs.specific(entry, error, "crash", [], None)[0]["label"].startswith(engine)
