"""Exercise Windows behavior both on the build host and in the Windows interpreter."""

import pytest

from ezgd.core import app_core, fixing
from ezgd.library import diagnose, manager
from ezgd.library.models import LibraryEntry, LibraryStatus
from pe_builder import build_pe
from test_release_fixes import core, install, zip_bytes  # noqa: F401


@pytest.fixture(autouse=True)
def windows(monkeypatch):
    for mod in (app_core, fixing, diagnose, manager):
        monkeypatch.setattr(mod, "IS_WINDOWS", True)


def check(tmp_path, text="", code=0, args="", symptom="", files=(), imports=()):
    exe = tmp_path / "Game.exe"
    exe.write_bytes(build_pe(list(imports)))
    for name in files:
        (tmp_path / name).touch()
    entry = LibraryEntry(title="Game", status=LibraryStatus.INSTALLED, executable=str(exe), launch_args=args, install_path=str(tmp_path))
    return diagnose.diagnose(entry, tmp_path / "unused", tmp_path / "log", protons=[], proton_name="",
                             evidence={"text": text, "exit_code": code}, symptom=symptom).to_dict()


@pytest.mark.parametrize("code,key", [(0xC0000005, "access"), (-1073741701, "image"), (0xC0000135, "dll")])
def test_status(tmp_path, code, key):
    result = check(tmp_path, code=code)
    assert result["findings"][0]["key"] == "windows-" + key
    assert not result["generated"] and "Proton" not in str(result) and "Vulkan" not in str(result)


@pytest.mark.parametrize("message,key", [("VCRUNTIME140_1.dll was not found", "vc"),
                                         ("Missing XINPUT1_3.dll", "directx"),
                                         ("You must install or update .NET", "dotnet")])
def test_runtime_help(tmp_path, message, key):
    result = check(tmp_path, message + " https://example.org", 0xC0000135)
    assert result["findings"][0]["fix"] == dict(kind="windows_support", value=key, label="Open Microsoft")
    assert "example.org" not in str(result)


def test_imports_and_architecture(tmp_path, monkeypatch):
    monkeypatch.setenv("SystemRoot", str(tmp_path / "Windows"))
    result = check(tmp_path, code=0xC0000135, imports=["VCRUNTIME140.dll"])
    assert result["findings"][0]["key"] == "windows-vc"
    (tmp_path / "helper.dll").write_bytes(build_pe([], bits=32))
    result = check(tmp_path, code=0xC000007B, imports=["helper.dll"])
    assert result["findings"][0]["key"] == "windows-architecture"


def test_graphics_is_optional(tmp_path):
    result = check(tmp_path, "DXGI_ERROR_DEVICE_HUNG", files=["UnityPlayer.dll"])
    assert result["findings"][0]["fix"]["value"] == "-force-d3d11"
    assert result["findings"][0]["confidence"] < fixing.Fixing.AUTO_FIX_CONFIDENCE
    assert not check(tmp_path, args="-my-option", symptom="black_screen")["findings"][0]["fix"]
    assert not check(tmp_path, "loaded VCRUNTIME140.dll")["findings"]


def test_scoped_log(tmp_path, monkeypatch):
    from ezgd.library.windows_diagnose import game_log
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    other = tmp_path / "LocalLow" / "Studio" / "Other" / "Player.log"
    other.parent.mkdir(parents=True)
    other.write_text("unrelated error")
    exe = tmp_path / "Game.exe"
    assert game_log(exe, "Unity") == ("", "")
    info = tmp_path / "Game_Data" / "app.info"
    info.parent.mkdir()
    info.write_text("Studio\nGame")
    log = other.parent.parent / "Game" / "Player.log"
    log.parent.mkdir()
    log.write_text("game error")
    assert game_log(exe, "Unity")[1] == "game error"
    info.write_text("..\nGame")
    assert game_log(exe, "Unity") == ("", "")


async def test_windows_repair_and_undo(core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {})
    core.library.update(e.id, launch_args="PROTON_USE_WINED3D=1 %command%")
    monkeypatch.setattr(core, "protondb_summary", lambda *_: pytest.fail("ProtonDB requested"))
    monkeypatch.setattr(core, "ge_proton_status", lambda: pytest.fail("GE-Proton requested"))
    monkeypatch.setattr(core.library, "_spawn", lambda *_: pytest.fail("Unexpected launch"))
    result = await core.fixing.fix_my_game(e.id)
    assert result["status"] == "changed", result
    assert not core.library.get(e.id).launch_args
    await core.fixing.undo_fix_my_game(e.id, result["before"])
    assert core.library.get(e.id).launch_args == "PROTON_USE_WINED3D=1 %command%"


async def test_windows_repair_files(core, tmp_path):
    import asyncio
    from ezgd.catalog.models import Game
    arc = tmp_path / "dl" / "G.zip"
    arc.parent.mkdir(exist_ok=True)
    arc.write_bytes(zip_bytes({"G/Game.exe": build_pe(["kernel32.dll"]), "G/data.pak": b"P" * 4000}))
    core.games.save(Game("steamrip", "2", "G", "https://steamrip.com/g2/"))
    eid = (await core.import_downloaded_file("steamrip:2", str(arc)))["entry_id"]
    for _ in range(200):
        if core.library.get(eid).executable and any(x["status"] == "completed" for x in
                                                   core.extraction_repo.for_library(eid)):
            break
        await asyncio.sleep(0.05)
    data = tmp_path / "games" / "G" / "G" / "data.pak"
    assert data.is_file()
    data.unlink()
    result = await core.fixing.fix_my_game(eid)
    assert result["status"] == "changed", result
    assert data.read_bytes() == b"P" * 4000


def test_windows_controller_reconnect(qtbot):
    from ezgd.ui.gamepad import Gamepads
    pads = Gamepads()
    actions = []
    pads.action.connect(actions.append)
    state = None
    pads._reader = lambda slot: state if slot == 0 else None
    for packet, keys in [(1, 0x1000), (2, 0), (3, 0x1000), (4, 0x1000), (5, 0), (6, 8)]:
        state = (packet, keys, 0, 0, 0, 0, 0, 0)
        pads.rescan()
    assert actions == ["a", "right"]
    state = None
    pads._poll_windows()
    assert not pads.devices and not pads._held
    state = (1, 0, 0, 0, 0, 0, 0, 0)
    pads.rescan()
    assert pads.family == "xbox"
    pads.stop()


def test_windows_ui(qtbot, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from PySide6.QtWidgets import QPushButton
    from ezgd.ui.dialogs import diagnose as dialog
    monkeypatch.setattr(dialog, "IS_WINDOWS", True)
    monkeypatch.setattr(dialog.DiagnoseDialog, "refresh", lambda self: None)
    bridge = SimpleNamespace(event=SimpleNamespace(connect=lambda *_: None, disconnect=lambda *_: None))
    actions = SimpleNamespace(bridge=bridge, core=SimpleNamespace(fixing=SimpleNamespace(fix_stats=lambda: {})), settings={})
    dlg = dialog.DiagnoseDialog(actions, SimpleNamespace(title="Game", id=1))
    qtbot.addWidget(dlg)
    dlg._show(check(tmp_path, "missing VCRUNTIME140.dll"))
    assert dlg.tabs.count() == 1 and dlg.try_btn.isHidden() and dlg.mode.isHidden()
    assert any(b.text() == "Open Microsoft" for b in dlg.findChildren(QPushButton))


def test_migrated_launch_method(monkeypatch, tmp_path):
    from ezgd.library.models import LaunchMethod
    from ezgd.platform import launcher
    monkeypatch.setattr(launcher, "IS_WINDOWS", True)
    for method in (LaunchMethod.AUTO, LaunchMethod.WINE, LaunchMethod.PROTON):
        assert launcher.resolve_method(tmp_path / "game.exe", method, []) == LaunchMethod.NATIVE


async def test_real_windows_child_exit(core, tmp_path):
    import asyncio
    import sys

    if sys.platform != "win32":
        pytest.skip("Requires the Windows launcher")
    game, root = install(core, tmp_path, {})
    script = root / "Test game #1.py"
    script.write_text("import sys\nprint('Missing VCRUNTIME140.dll')\nsys.exit(7)\n")
    game.executable = sys.executable
    game.launch_args = f'"{script}"'
    core.library.repo.update(game)
    plan = core.library.launch(game.id, confirmed=True)
    assert plan.argv == [sys.executable, str(script)] and "WINEDEBUG" not in plan.env
    for _ in range(100):
        await asyncio.sleep(0.1)
        core.library.reap()
        if not core.library.is_running(game.id):
            break
    report = await core.fixing.diagnose_game(game.id)
    assert report["run"]["exit_code"] == 7
    assert report["findings"][0]["key"] == "windows-vc"
