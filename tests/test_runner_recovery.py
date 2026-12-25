"""Offline runner recovery. All games, tools, and error dialogs are synthetic."""
from types import SimpleNamespace

from ezgd.library import proton_checks as pc
from ezgd.platform.steam import ProtonInstall
from test_release_fixes import core, install  # noqa: F401
from test_super_deep import fake_trials

ERROR = r'0158:trace:msgbox:MSGBOX_OnInit L"Failed to load widget_runtime.dll.\nError code: 126"'


def setup(core, tmp_path, monkeypatch, official=True):
    entry, _ = install(core, tmp_path, {}, log="=== 2026-12-17 12:01:00 native\n" + ERROR +
                          "\n=== exited with code 0 after 9s\n")
    root = tmp_path / "Steam"
    custom = root / "compatibilitytools.d" / "Community Latest"
    custom.mkdir(parents=True)
    (custom / "proton").write_text("unverified")
    if official:
        path = root / "steamapps/common/Proton - Experimental"
        path.mkdir(parents=True)
        (path / "proton").write_text("fake")
    monkeypatch.setattr(core.library, "steam_root", lambda: root)
    core.library.protons(refresh=True)
    core.library.update(entry.id, proton_version=custom.name)
    return entry.id


def test_steam_names_still_require_official_location(tmp_path):
    lib = SimpleNamespace(steam_root=lambda: tmp_path)
    for name in ("Proton - Experimental", "Proton Experimental", "Proton - Hotfix"):
        official = ProtonInstall(name, tmp_path / "steamapps/common" / name)
        official.path.mkdir(parents=True)
        official.script.write_text("ok")
        assert pc.allowed(lib, official, {}, None)
        fake = ProtonInstall(name, tmp_path / "compatibilitytools.d" / name)
        fake.path.mkdir(parents=True)
        fake.script.write_text("fake")
        assert not pc.allowed(lib, fake, {}, None)
        official.script.unlink()
        official.script.symlink_to(fake.script)
        assert not pc.allowed(lib, official, {}, None)


async def test_verified_runner_confirmed_before_switch(core, tmp_path, monkeypatch):
    eid = setup(core, tmp_path, monkeypatch)
    calls = fake_trials(core, monkeypatch, lambda *_: True)
    result = await core.fixing.fix_my_game(eid, mode="super_deep")
    assert result["status"] == "trying", result
    assert len(calls) >= 2 and all(ov == {"proton_version": "Proton - Experimental"} for ov in calls)
    assert core.library.get(eid).proton_version == "Proton - Experimental"


async def test_unverified_runner_still_diagnoses(core, tmp_path, monkeypatch):
    eid = setup(core, tmp_path, monkeypatch, official=False)
    calls = fake_trials(core, monkeypatch, lambda *_: True)
    result = await core.fixing.fix_my_game(eid, mode="super_deep")
    assert not calls and result["status"] == "not_fixed", result
    assert "widget_runtime.dll" in result["reason"]
    assert result["analysis"]["load_failures"][0]["dll"] == "widget_runtime.dll"
    assert core.library.get(eid).proton_version == "Community Latest"


async def test_loader_failure_overrules_false_menu(core, tmp_path, monkeypatch):
    eid = setup(core, tmp_path, monkeypatch)
    calls = fake_trials(core, monkeypatch, lambda *_: (True, ERROR))
    result = await core.fixing.fix_my_game(eid, mode="super_deep")
    assert result["status"] == "not_fixed", result
    assert "widget_runtime.dll" in result["reason"]
    assert len(calls) > 1 and all(ov["proton_version"] == "Proton - Experimental" for ov in calls)
    assert core.library.get(eid).proton_version == "Community Latest"


def test_dynamic_dependencies_are_discovered_without_loading(tmp_path):
    from pe_builder import build_pe
    exe = tmp_path / "Demo.exe"
    exe.write_bytes(build_pe([]))
    entry = SimpleNamespace(executable=str(exe), install_path=str(tmp_path))
    library = tmp_path / "plugin" / "Widget_Runtime.dll"
    library.parent.mkdir()
    library.write_bytes(build_pe(["indirect.dll"]))
    rows = pc.load_report(entry, tmp_path / "prefix", [], ERROR)
    assert rows[0]["elsewhere"] and rows[0]["dependencies"] == ["indirect.dll"]
    assert "indirect.dll" in pc.load_reason(rows)
    library.write_bytes(build_pe([], bits=32))
    assert "32-bit" in pc.load_reason(pc.load_report(entry, tmp_path / "prefix", [], ERROR))


async def test_retry_settings_keep_the_verified_runner(core, tmp_path, monkeypatch):
    eid = setup(core, tmp_path, monkeypatch)
    calls = fake_trials(core, monkeypatch, lambda _, ov, n: n > 1 and len(ov) > 1)
    result = await core.fixing.fix_my_game(eid, mode="super_deep")
    assert len(calls) >= 3 and all(ov["proton_version"] == "Proton - Experimental" for ov in calls)
    assert result["status"] == "trying", result
    assert core.library.get(eid).proton_version == "Proton - Experimental"


async def test_multiple_verified_tools_prioritize_missing_library(core, tmp_path, monkeypatch):
    eid = setup(core, tmp_path, monkeypatch)
    other = core.library.steam_root() / "steamapps/common/Proton 9.0"
    other.mkdir()
    (other / "proton").write_text("fake")
    folder = other / "files/lib64/wine/x86_64-windows"
    folder.mkdir(parents=True)
    (folder / "widget_runtime.dll").touch()
    calls = fake_trials(core, monkeypatch, lambda _, ov, n: ov["proton_version"] != other.name)
    result = await core.fixing.fix_my_game(eid, mode="super_deep")
    assert calls[0]["proton_version"] == other.name
    assert result["status"] == "trying", result
    assert core.library.get(eid).proton_version == "Proton - Experimental"


async def test_default_custom_runner_recovers_without_changing_global_default(core, tmp_path, monkeypatch):
    eid = setup(core, tmp_path, monkeypatch)
    core.library.update(eid, proton_version=None)
    core.settings.set("proton_version", "Community Latest")
    calls = fake_trials(core, monkeypatch, lambda *_: True)
    result = await core.fixing.fix_my_game(eid, mode="super_deep")
    assert result["status"] == "trying" and len(calls) >= 2
    assert all(ov["proton_version"] == "Proton - Experimental" for ov in calls)
    assert core.settings.settings.proton_version == "Community Latest"
    assert core.library.get(eid).proton_version == "Proton - Experimental"


async def test_unstable_runner_change_is_not_saved(core, tmp_path, monkeypatch):
    eid = setup(core, tmp_path, monkeypatch)
    calls = fake_trials(core, monkeypatch, lambda _, ov, n: n == 1)
    result = await core.fixing.fix_my_game(eid, mode="super_deep")
    assert len(calls) > 2 and not result["applied"]
    assert core.library.get(eid).proton_version == "Community Latest"
