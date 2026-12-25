"""Replay issues in temporary libraries without a real Steam account, game, or controller."""
import json
from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest

from ezgd.library import advanced, fixgen, gameplay, manager
from ezgd.library import proton_checks as pc, repair_state, saves, script_repair as sr, trial_lab as lab
from ezgd.library.models import LaunchMethod
from ezgd.library.super_deep import Limits, Session, safe_args
from ezgd.platform import pe
from ezgd.sources.base import SourceError
from test_release_fixes import core, install  # noqa: F401
from test_super_deep import entry, fake_trials  # noqa: F401


@pytest.mark.parametrize("env", [
    {"DXVK_FILTER_DEVICE_NAME": "GeForce RTX 4060 Laptop GPU", "__NV_PRIME_RENDER_OFFLOAD": "1",
     "__GLX_VENDOR_LIBRARY_NAME": "nvidia", "__VK_LAYER_NV_optimus": "NVIDIA_only"},
    {"DRI_PRIME": "1", "VKD3D_FILTER_DEVICE_NAME": "Radeon RX 6800"},
    {"PULSE_LATENCY_MSEC": "90"}, {"WINE_CPU_TOPOLOGY": "8:0,1,2,3,4,5,6,7"},
    {"HOST_LC_ALL": "en_US.UTF-8"}])
def test_generator_parity(env):
    assert safe_args(fixgen.with_env("-windowed", env))


@pytest.mark.parametrize("args", [
    "DRI_PRIME=1;echo hi %command%", "PULSE_LATENCY_MSEC=123 %command%", "__GLX_VENDOR_LIBRARY_NAME=x %command%",
    "DXVK_FILTER_DEVICE_NAME='a'$(echo x) %command%", "VKD3D_SHADER_CACHE_PATH=foo %command%",
    "DXVK_LOG_PATH=/home %command%", "bash %command%", "LD_PRELOAD=foo %command%", "x%command%"])
def test_filter_rejects_unrelated_assignments(args):
    assert not safe_args(args)


async def test_steam_trial_uses_copy_and_requests_real_verification(core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {})
    core.library.update(e.id, launch_method="steam")
    fake_trials(core, monkeypatch, lambda *a: True)
    trial = core.library.run_trial

    def check(*args, trial_entry, **kw):
        assert trial_entry.launch_method is LaunchMethod.AUTO
        assert trial_entry.steam_app_id == e.steam_app_id
        return trial(*args, trial_entry=trial_entry, **kw)
    monkeypatch.setattr(core.library, "run_trial", check)
    verdict = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert verdict["steam_verify"] and verdict["status"] == "seen"
    assert core.library.get(e.id).launch_method is LaunchMethod.STEAM


@pytest.mark.parametrize("symptom, gen", [("mods", "mods:doorstop"), ("settings", "clean:user")])
async def test_repeated_menu_options_require_selection(core, tmp_path, monkeypatch, symptom, gen):
    e, _ = install(core, tmp_path, {})
    calls = fake_trials(core, monkeypatch, lambda d, ov, n: ov.get("launch_args") != "-bad")
    monkeypatch.setattr(core.library, "trial_candidates", lambda *a, **k: [
        dict(label=args, gen_id=gen, overrides={"launch_args": args}) for args in ("-bad", "-good")])
    result = await core.fixing.fix_my_game(e.id, mode="super_deep", symptom=symptom)
    assert [item["label"] for item in result["menu_choices"]] == ["-good"]
    assert not core.library.get(e.id).launch_args
    assert calls.count({"launch_args": "-good"}) == 2
    key = result["menu_choices"][0]["key"]
    result = await core.fixing.fix_my_game(e.id, mode="super_deep", symptom=symptom, menu_choice=key)
    assert result["status"] == "trying"
    assert core.library.get(e.id).launch_args == "-good"


def test_failure_comparison():
    old = dict(text="01:05:07 000a:err: failed to open 0x12345678\nhello")
    new = dict(text="02:15:45 001b:err: failed to open 0x12343232\nloading")
    assert not lab.advanced_past(old, new)
    assert lab.advanced_past(old, dict(text="fatal error in d3d12"))
    assert not lab.advanced_past(old, dict(text="hello"))
    with pytest.raises(ValueError):
        Limits(minutes=0)


async def test_layered_assets_and_launch_change(core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {"Game/menu.png": b"bad"})
    archive = tmp_path / "g.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.write(root / "Game/Game.exe", "Game/Game.exe")
        z.writestr("Game/menu.png", b"new")
    monkeypatch.setattr(core, "_extraction_records", lambda _: [dict(archive=str(archive), dest=str(root))])
    monkeypatch.setattr(advanced, "evidence_choices", lambda *a: (
        [dict(label="d3d", overrides=dict(launch_args="-dx11"))], [], None))
    fake_trials(core, monkeypatch, lambda d, ov, n: (
        (d / "Game/menu.png").read_bytes() == b"new" and ov.get("launch_args") == "-dx11"))
    verdict = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert verdict["status"] == "fixed", verdict
    assert verdict["analysis"]["retained"] == ["assets"]
    assert (root / "Game/menu.png").read_bytes() == b"new"
    assert core.library.get(e.id).launch_args == "-dx11"


def test_provider_matrix_distinguishes_unknown_missing_and_export(entry, tmp_path, monkeypatch):
    runner = SimpleNamespace(name="new", path=tmp_path / "new")
    folder = runner.path / "files/lib64/wine/x86_64-windows"
    folder.mkdir(parents=True)
    (folder / "test.dll").touch()
    monkeypatch.setattr(pe, "read_pe", lambda *a, **k: pe.PEInfo(pe.MACHINE_AMD64, exports={"Good"}))
    report = {"unimplemented": ["test.dll.Good", "test.Absent", "unknown.dll!Maybe"]}
    row = pc.compare_builds(entry, report, [runner], None)["new"]
    assert row == dict(exported=["test.dll!Good (64-bit)"], absent=["test.dll!Absent (64-bit)"],
                       unknown=["unknown.dll!Maybe (64-bit)"])


async def test_exported_stub_recurs_even_at_menu(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    monkeypatch.setattr(advanced, "evidence_choices", lambda *a: (
        [dict(label="bad", overrides=dict(launch_args="-bad")),
         dict(label="good", overrides=dict(launch_args="-good"))], [], None))
    fake_trials(core, monkeypatch, lambda d, ov, n: (
        bool(ov), "" if ov.get("launch_args") == "-good" else "unimplemented function foo.dll.Render"))
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert result["status"] == "fixed" and core.library.get(e.id).launch_args == "-good"
    assert any(t["result"] == "symptom" for t in result["analysis"]["api_trials"])


def test_incremental_hashing(entry, tmp_path, monkeypatch):
    monkeypatch.setattr(lab, "REFERENCE_BATCH", 3)
    archive = tmp_path / "big.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("start.exe", b"MZ")
        z.writestr("map.pak", b"more than one batch")
        z.writestr("sound.bank", b"large")
        z.writestr("player.sav", b"ignored")
    changes = {}
    checked, diff, notes = lab.references(entry, [dict(dest=entry.install_path, archive=str(archive))],
                                         None, None, None, tmp_path, tmp_path, changes)
    assert checked == 3 and set(diff) == {"map.pak", "sound.bank"} and not notes
    assert changes["map.pak"][0].read_bytes() == b"more than one batch"


def test_controller_reappears_and_never_opened():
    watch = gameplay.Watch("a", "controller", advanced=True)
    entry = SimpleNamespace(id=8, controller_profile="steam")
    calls = []
    library = SimpleNamespace(input_layout=SimpleNamespace(watched={8}, held=False), reconnect_controller=calls.append)
    for i in range(40):
        watch.retry_controller(library, entry, i)
    assert not calls
    watch.pad.pads = [{"physical": "one", "virtual": False}]
    watch.retry_controller(library, entry, 41)
    watch.retry_controller(library, entry, 51)
    assert calls == [8]
    watch.pad.pads = [{"physical": "two", "virtual": True}]
    watch.retry_controller(library, entry, 97)
    watch.retry_controller(library, entry, 107)
    assert len(calls) == 2


def test_alias_script(entry):
    root = Path(entry.install_path)
    (root / "main.py").write_text("import icons as ui\nload(ui.NAME)")
    (root / "icons.py").write_text('NAME = "logo.png"')
    (root / "Logo.png").write_bytes(b"data")
    patch = sr.propose(entry, "main.py", 2, "No such file or directory: 'logo.png'")
    assert patch.name == "icons.py" and patch.new == "Logo.png"


def test_mod_issues(entry):
    root = Path(entry.install_path)
    a = root / "Mods/a"
    b = root / "Mods/b"
    for folder in (a, b):
        folder.mkdir(parents=True)
    (a / "manifest.json").write_text(json.dumps(dict(UniqueID="a", Version="1", loadOrder=2,
                                                      Dependencies=[dict(UniqueID="b")])))
    (b / "manifest.json").write_text(json.dumps(dict(UniqueID="b", loadOrder=1, Dependencies=[
        dict(UniqueID="c"), dict(UniqueID="a", MinimumVersion="2.0")])))
    suspects, notes = lab.dependencies(entry, lab.plugins(entry))
    assert "Mods/b" in suspects
    assert all(any(s in line for line in notes) for s in ("newer", "not found", "Load a", "Circular"))


def test_launcher_handoff_confined_to_session(entry, tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "_prefix_processes", lambda p: [])
    proc_root = tmp_path / "proc"
    for pid, session in ((100, 6), (101, 9)):
        node = proc_root / str(pid)
        node.mkdir(parents=True)
        (node / "stat").write_text(f"{pid} (test) R 1 5 {session}")
        (node / "cmdline").write_bytes(entry.executable.encode() + b"\0")
    assert manager._trial_children(SimpleNamespace(pid=6), tmp_path, Path(entry.install_path), proc_root) == {100: "start.exe"}


def test_linux_mounts_and_case(entry, tmp_path):
    root = Path(entry.install_path)
    (root / "UI").touch()
    (root / "ui").touch()
    mounts = tmp_path / "mounts"
    mounts.write_text("1 0 1:1 / / ro,noexec - exfat dev rw\n")
    assert len(lab.filesystem(entry, None, mounts)) == 4


async def test_separate_save_copy_and_stale_candidate(core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {})
    users = saves.users_dir(core.library.prefix_dir(e.id))
    slot = users / "steamuser/Documents/Game/slot.sav"
    slot.parent.mkdir(parents=True)
    slot.write_bytes(b"data")
    core.library.backup_saves(e.id)
    slot.write_bytes(b"")
    fake_trials(core, monkeypatch, lambda *a: True)
    verdict = await core.fixing.fix_my_game(e.id, mode="super_deep", symptom="load_save")
    choice = verdict["analysis"]["save_copies"][0]
    result = await core.fixing.export_save_candidate(e.id, verdict["attempt"], choice["key"])
    assert result.read_bytes() == b"data" and not result.is_relative_to(users)
    assert not slot.read_bytes()
    slot.write_bytes(b"new")
    with pytest.raises(ValueError):
        await core.fixing.export_save_candidate(e.id, verdict["attempt"], choice["key"])
    assert slot.read_bytes() == b"new"


async def test_follow_play_failure_on_same_build(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    fake_trials(core, monkeypatch, lambda *a: True)
    first = await core.fixing.fix_my_game(e.id, mode="super_deep")
    repair_state.write(core.fixing._state_file(e.id, "played"), dict(attempt=first["attempt"], issues=["save-load"]))
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert result["symptom"] == "load_save"
    assert result["verify_play"] and result["status"] != "fixed"
    other = await core.fixing.fix_my_game(e.id, mode="super_deep", symptom="mods")
    assert other["symptom"] == "mods"


async def test_gate_holds_for_copy_and_retest(core, tmp_path):
    e, _ = install(core, tmp_path, {})
    with pytest.raises(SourceError):
        await core.fixing.export_save_candidate(e.id, "x", "y")
    with pytest.raises(SourceError):
        await core.fixing.fix_my_game(e.id, mode="super_deep", menu_choice="x")


def test_proton_api_denominator():
    from ezgd.library import repair_reports
    row = dict(mode="super_deep", entry=1, status="fixed", confirmed_setup=True, player=True,
               api_blockers=["mfplat.dll!MFStartup"])
    stats = repair_reports.benchmark([row, row, dict(row, entry=2, player=False),
                                      dict(row, entry=3, observed_issues=["crash"]), dict(row, entry=4, api_blockers=[])])
    assert (stats["api_confirmed"], stats["api_cases"]) == (1, 3)


def test_graphics_fallbacks(entry, monkeypatch):
    entry.launch_args = ""
    monkeypatch.setattr(pc.diagnose, "engine_of", lambda p: "Unity")
    cases = pc.fallbacks(entry, "d3d12 failed dxgi HDR shader cache corrupt refresh rate invalid")
    args = [r["overrides"]["launch_args"] for r in cases]
    assert all(safe_args(x) for x in args)
    assert any("DXVK_HDR=0" in x for x in args) and any("force-d3d11" in x for x in args)
    assert not pc.fallbacks(entry, "unknown problem")


async def test_first_launch_initialization_never_runs_steam_shortcut(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    core.library.update(e.id, launch_method="steam")
    prefix = tmp_path / "test-prefix"
    tool = SimpleNamespace(name="Proton Experimental", path=tmp_path / "runner")
    cmd = tool.path / "files/lib64/wine/x86_64-windows/cmd.exe"
    cmd.parent.mkdir(parents=True)
    cmd.touch()
    monkeypatch.setattr(core.library, "_proton_named", lambda *args: tool)
    def plan(eid, overrides):
        assert overrides["launch_method"] is LaunchMethod.PROTON
        assert overrides["prefix_dir"] == str(prefix) and overrides["executable"] == str(cmd)
        return SimpleNamespace(env={})
    monkeypatch.setattr(core.library, "launch_plan", plan)
    def spawn(*args):
        (prefix / "system.reg").touch()
        return SimpleNamespace(wait=lambda **kwargs: 0)
    monkeypatch.setattr(core.library, "_spawn", spawn)
    monkeypatch.setattr(manager, "_stop_prefix_processes", lambda p: None)
    assert core.library.init_prefix(e.id, prefix)
    assert core.library.get(e.id).launch_method is LaunchMethod.STEAM


async def test_budget_progress_and_explicit_cap(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    def follow(*args):
        return [dict(label="candidate", overrides={"launch_args": "-candidate"})], [], None
    monkeypatch.setattr(advanced, "evidence_choices", follow)
    fake_trials(core, monkeypatch, lambda d, ov, n: (False, "second failed" if ov else "initial failed"))
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert 24 < result["analysis"]["budget"] <= 40
    repair_state.write(core.paths.data / "diagnosis" / "super-deep.json", dict(launches=5))
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert result["analysis"]["budget"] == 5 and result["analysis"]["tests"] <= 5


async def test_deadline_prevents_trial(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    called = fake_trials(core, monkeypatch, lambda *a: True)
    session = Session(core, e, lambda *a: None)
    session.deadline = 0
    with pytest.raises(SourceError, match="time limit"):
        session.launch(e.id, {}, 1, None)
    assert not called


def test_verified_recipe_requires_every_component_and_positive_feedback(entry):
    components = [dict(label="runner", overrides={"proton_version": "Proton Experimental"}),
                  dict(label="graphics", overrides={"launch_args": "-dx11"}),
                  dict(label="runtime", overrides={"winetricks": ["quartz"]})]
    combined = dict(proton_version="Proton Experimental", launch_args="-dx11", winetricks=["quartz"])
    key = repair_state.digest(combined)
    assert advanced.recipe_combinations(entry, components, {key: 1})[key]["overrides"] == combined
    assert not advanced.recipe_combinations(entry, components, {key: -1})
    assert not advanced.recipe_combinations(entry, components[1:], {key: 1})


async def test_discard_unnecessary_file_restore(core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {"Game/menu.png": b"customized"})
    archive = tmp_path / "g.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.write(root / "Game/Game.exe", "Game/Game.exe")
        z.writestr("Game/menu.png", b"factory")
    monkeypatch.setattr(core, "_extraction_records", lambda _: [dict(archive=str(archive), dest=str(root))])
    monkeypatch.setattr(advanced, "evidence_choices", lambda *a: (
        [dict(label="d3d", overrides=dict(launch_args="-dx11"))], [], None))
    fake_trials(core, monkeypatch, lambda d, ov, n: ov.get("launch_args") == "-dx11")
    verdict = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert verdict["status"] == "fixed" and not verdict["analysis"]["retained"]
    assert (root / "Game/menu.png").read_bytes() == b"customized"
    assert core.library.get(e.id).launch_args == "-dx11"


async def test_restore_only_the_asset_needed_to_start(core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {"Game/menu.png": b"broken", "Game/custom.ogg": b"custom"})
    archive = tmp_path / "factory.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.write(root / "Game/Game.exe", "Game/Game.exe")
        z.writestr("Game/menu.png", b"correct")
        z.writestr("Game/custom.ogg", b"original")
    monkeypatch.setattr(core, "_extraction_records", lambda _: [dict(archive=str(archive), dest=str(root))])
    fake_trials(core, monkeypatch, lambda d, ov, n: (d / "Game/menu.png").read_bytes() == b"correct")
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert result["analysis"]["restored_assets"] == ["Game/menu.png"]
    assert (root / "Game/menu.png").read_bytes() == b"correct"
    assert (root / "Game/custom.ogg").read_bytes() == b"custom"
