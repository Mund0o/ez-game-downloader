"""Offline Super Deep regressions. Gating is only lifted inside individual tests."""
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from ezgd.library import (advanced, diagnose, engine_repairs, environment_repair as recovery, gameplay,
                          proton_checks, repair_reports, script_repair as sr)
from ezgd.library.super_deep import safe_args
from ezgd.sources.base import SourceError
from pe_builder import build_pe
from test_release_fixes import core, install  # noqa: F401
from test_super_deep import entry, fake_trials  # noqa: F401


async def test_missing_exe_uses_standard_recovery(core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {})
    target = root / "Game/Game.exe"
    other = root / "Game/Working.exe"
    target.rename(other)
    calls = fake_trials(core, monkeypatch, lambda *args: True)
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert calls and Path(core.library.get(e.id).executable) == other, result
    assert result["status"] == "changed"


async def test_replan_new_error_and_keep_first_fix(core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {})
    def outcome(d, ov, n):
        args = ov.get("launch_args", "")
        if "-first" not in args:
            return False, "first failed"
        if "-second" not in args:
            return False, "second failed"
        return True

    calls = fake_trials(core, monkeypatch, outcome)
    seen = []
    def follow(core, entry, ev, diagnosis):
        title = ev["text"].split()[0]
        seen.append(title)
        return [dict(label=title, overrides={"launch_args": "-" + title})], [title], None
    monkeypatch.setattr(advanced, "evidence_choices", follow)
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert result["status"] == "fixed", result.get("failures")
    assert seen[:2] == ["first", "second"]
    assert calls[-2] == calls[-1]
    assert all(v in core.library.get(e.id).launch_args for v in ("-first", "-second"))


async def test_three_way_solution(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    changes = ["no_esync", "no_fsync", "wined3d"]
    def probe(d, ov, n):
        return set(ov.get("compat", {}).get("options", [])) == set(changes)
    calls = fake_trials(core, monkeypatch, probe)
    def follow(core, entry, ev, diagnosis):
        candidates = [dict(label=key, overrides={"compat": dict(entry.compat_config.to_dict(), options=[key])})
                      for key in changes]
        return candidates, [], None
    monkeypatch.setattr(advanced, "evidence_choices", follow)
    original = core.library.run_trial
    def trial(*args, **kw):
        return dict(original(*args, **kw), progress=["game window opened"])
    monkeypatch.setattr(core.library, "run_trial", trial)
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert result["status"] == "fixed", result.get("failures")
    assert len(calls) <= 24 and set(core.library.get(e.id).compat_config.options) == set(changes)


def test_edit_path_requires_both_roots(entry, tmp_path):
    live = Path(entry.install_path)
    copied = tmp_path / "copy"
    copied.mkdir()
    trial = SimpleNamespace(install_path=str(copied))
    prefix = tmp_path / "pfx"
    def remap(path):
        return advanced.remap([dict(kind="ini", path=str(path))], entry, trial, prefix, tmp_path / "new")[0]
    assert remap(live / "Engine.ini")["path"] == str(copied / "Engine.ini")
    assert remap(prefix / "settings.ini")["path"] == str(tmp_path / "new/settings.ini")
    (copied / "bad").symlink_to(live)
    for path in (live / "../x.ini", tmp_path / "private.ini", live / "bad/x.ini", live / "start.exe"):
        with pytest.raises(ValueError):
            remap(path)


@pytest.mark.parametrize("succeeds", [True, False])
async def test_archive_asset_recovery_needs_matching_game_and_passes(core, tmp_path, monkeypatch, succeeds):
    e, root = install(core, tmp_path, {"Game/menu.png": b"bad"})
    archive = tmp_path / "G.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.write(root / "Game/Game.exe", "Game/Game.exe")
        z.writestr("Game/menu.png", b"new")
        z.writestr("Game/music.ogg", b"song")
        z.writestr("Game/saves/player.png", b"never")
    monkeypatch.setattr(core, "_extraction_records", lambda _: [dict(archive=str(archive), dest=str(root))])
    def probe(d, ov, n):
        assert (root / "Game/menu.png").read_bytes() == b"bad"
        if n == 3 and not succeeds:
            core.fixing._trial_cancel.set()
        return (d / "Game/menu.png").read_bytes() == b"new" and (d / "Game/music.ogg").exists()
    fake_trials(core, monkeypatch, probe)
    verdict = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert verdict["status"] == ("fixed" if succeeds else "cancelled"), verdict
    assert (root / "Game/menu.png").read_bytes() == (b"new" if succeeds else b"bad")
    assert not (root / "Game/saves/player.png").exists()
    if succeeds:
        assert (root / verdict["analysis"]["asset_backup"] / "Game/menu.png").read_bytes() == b"bad"


def test_prefix_replacement_preserves_saves(tmp_path):
    pfx = tmp_path / "game-1"
    seed = tmp_path / "scratch/fresh"
    for folder in (pfx, seed):
        (folder / "pfx").mkdir(parents=True)
        (folder / "pfx/system.reg").write_text(folder.name)
    save = Path("pfx/drive_c/users/steamuser/Documents/Slot/save.sav")
    (pfx / save).parent.mkdir(parents=True)
    (pfx / save).write_text("first")
    stamp = recovery.migrate(pfx, seed, None)
    assert (seed / save).read_text() == "first"
    library = SimpleNamespace(prefix_dir=lambda _: pfx, is_running=lambda _: False)
    (pfx / save).write_text("other")
    with pytest.raises(ValueError):
        recovery.promote(library, 1, seed, stamp, None)
    stamp = recovery.migrate(pfx, seed, None)
    old = recovery.promote(library, 1, seed, stamp, None)
    assert (old / save).read_text() == (pfx / save).read_text() == "other"
    assert (pfx / "pfx/system.reg").read_text() == "fresh"


def test_dependency_chains(entry, tmp_path):
    root = Path(entry.install_path)
    Path(entry.executable).write_bytes(build_pe(["ui.dll", "wrong.dll"]))
    (root / "ui.dll").write_bytes(build_pe(["msvcr120.dll"]))
    (root / "wrong.dll").write_bytes(build_pe([], bits=32))
    scan = proton_checks.scan(entry, tmp_path / "pfx", None, "")
    assert any(row["chain"] == ["start.exe", "ui.dll", "msvcr120.dll"] for row in scan["dependencies"])
    assert any(row["issue"] == "architecture mismatch" for row in scan["dependencies"])


def test_multifile_constant_function_and_cycle(entry):
    root = Path(entry.install_path)
    (root / "main.py").write_text("from helper import logo\nload(logo())")
    (root / "helper.py").write_text("from icons import NAME\ndef logo():\n    return NAME\n")
    (root / "icons.py").write_text('NAME = "logo.png"')
    (root / "Logo.png").write_bytes(b"data")
    error = "No such file or directory: 'logo.png'"
    patch = sr.propose(entry, "main.py", 2, error)
    assert patch.name == "icons.py" and patch.new == "Logo.png"
    (root / "icons.py").write_text("from other import NAME")
    (root / "other.py").write_text("from icons import NAME")
    assert not sr.propose(entry, "main.py", 2, error)


@pytest.mark.parametrize("filename,line,error,new", [
    ("a.rpy", "$ n = sys.maxint", "AttributeError: module 'sys' has no attribute 'maxint'", "sys.maxsize"),
    ("a.js", "var n = Number.parseFloat(x)", "TypeError: Number.parseFloat is not a function", "parseFloat"),
    ("a.gd", "var n = linear2db(v)", 'Function "linear2db()" not found', "linear_to_db"),
])
def test_additional_rules(entry, filename, line, error, new):
    (Path(entry.install_path) / filename).write_text(line)
    assert sr.propose(entry, filename, 1, error).new == new
    assert not sr.propose(entry, filename, 1, "other failure")


@pytest.mark.parametrize("source", [True, False])
def test_extra_engines(entry, source):
    root = Path(entry.install_path)
    entry.launch_args = ""
    entry.compat_config = SimpleNamespace(to_dict=lambda: {"options": []})
    if source:
        (root / "bin").mkdir()
        (root / "bin/engine.dll").touch()
        (root / "base").mkdir()
        (root / "base/gameinfo.txt").touch()
    else:
        (root / "data.win").touch()
        (root / "options.ini").touch()
    assert diagnose.engine_of(Path(entry.executable)) == ("Source" if source else "GameMaker")
    options = engine_repairs.specific(entry, "D3D11 swapchain failed", "black_screen", [], None)
    assert "wined3d" in options[-1]["overrides"]["compat"]["options"]
    if source:
        assert "-windowed" in options[0]["overrides"]["launch_args"]


def test_layer_comparison(entry):
    entry.launch_args = ""
    choices = [dict(overrides={"proton_version": name}) for name in
               ("Proton 9.0 + DXVK 2.2", "Proton 10.0 + DXVK 2.2", "Proton 10.0 + VKD3D-Proton 2.11")]
    result = engine_repairs.specific(entry, "D3D12 VKD3D crash", "", choices, SimpleNamespace(name="Proton 10.0"))
    assert result == choices[-1:]


def test_profile_recovery(entry, tmp_path):
    entry.launch_args = ""
    options, dirs = recovery.windows_options(entry, "Documents not found\nfailed to set locale\nfont missing", tmp_path)
    assert dirs == ["Documents"] and len(options) == 2
    assert safe_args(options[-1]["overrides"]["launch_args"])
    recovery.directories(tmp_path, dirs)
    assert (tmp_path / "pfx/drive_c/users/steamuser/Documents").is_dir()
    with pytest.raises(ValueError):
        recovery.directories(tmp_path, ["../../etc"])
    assert not advanced.runtime_verbs(["unknown"])
    assert advanced.runtime_verbs(["corefonts", "vcrun2022"])


async def test_offer_conflict_and_undo(core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {"Game/Mods/a.dll": b"mod", "Game/Mods/b.dll": b"other"})
    name = "Game/Mods/a.dll"
    fake_trials(core, monkeypatch, lambda d, *_: not (d / name).is_file())
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert (root / name).is_file()
    with pytest.raises(SourceError):
        await core.fixing.change_verified_mods(e.id, "invalid")
    (root / name).write_bytes(b"updated")
    with pytest.raises(SourceError):
        await core.fixing.change_verified_mods(e.id, result["attempt"])
    (root / name).write_bytes(b"mod")
    await core.fixing.change_verified_mods(e.id, result["attempt"])
    assert not (root / name).exists() and (root / "Game/Mods/b.dll").exists()
    monkeypatch.setattr(sr, "SUPER_DEEP_READY", False)
    await core.fixing.change_verified_mods(e.id)
    assert (root / name).read_bytes() == b"mod"


def test_hardware_filter(entry):
    entry.launch_args = ""
    (Path(entry.install_path) / "UnityPlayer.dll").touch()
    options = advanced.hardware_options(entry, "slow", "DXVK", {"cpu": {"cores": 4}, "vram_mb": [2048]})
    assert len(options) == 2 and all(safe_args(c["overrides"]["launch_args"]) for c in options)
    assert not advanced.hardware_options(entry, "slow", "DXVK", {"cpu": {"cores": 8}, "vram_mb": [8096]})


def test_steam_controller_loss_has_bounded_retries():
    watch = gameplay.Watch("a", "controller", advanced=True)
    watch.pad.pad_losses = 1
    watch.pad.pads = [{"virtual": True}]
    calls = []
    library = SimpleNamespace(input_layout=SimpleNamespace(watched={5}, held=False), reconnect_controller=calls.append)
    entry = SimpleNamespace(id=5, controller_profile="steam")
    for elapsed in range(1200):
        watch.retry_controller(library, entry, elapsed)
    assert calls == [5] * 3
    watch.retries = 0
    watch.pad.opened = {"a": {}}
    watch.retry_controller(library, entry, 1300)
    assert watch.retries == 0


def test_activity_and_resource_pressure():
    watch = gameplay.Watch("a", "", advanced=True)
    watch.observe("Compiling shaders 3%", 55)
    assert watch.stall(60) == "shader-compilation"
    watch.observe("Compiling shaders 3%", 110)
    assert watch.stall(110) == "freeze"
    watch.observe("Loading 50%", 120)
    assert watch.stall(135) == "loading-progress"
    watch.observe("out of video memory", 180)
    assert watch.stall(189) == "memory-pressure"


def test_recipe_feedback_and_update(tmp_path):
    row = dict(id="a", trial_setup="f"*64, recipe="e"*64)
    advanced.record_recipe(tmp_path, row, True)
    assert advanced.recipes(tmp_path, row["recipe"]) == {"f"*64: 1}
    advanced.record_recipe(tmp_path, row, False)
    assert advanced.recipes(tmp_path, row["recipe"]) == {"f"*64: -1}
    assert not advanced.recipes(tmp_path, "other")
    before = dict(game="a", gpu="b", proton="c")
    assert advanced.drift(before, dict(before, gpu="updated", proton="new")) == ["gpu", "proton"]


def test_benchmark_counts_unresolved_and_deduplicates():
    first = dict(entry=1, build="one", symptom="freeze", mode="super_deep", status="fixed",
                 menu_verified=True, player=True, confirmed_setup=True, play_verified=True)
    result = repair_reports.benchmark([first, first, dict(first, entry=2, mode="deep"),
                                       dict(first, entry=3, status="cancelled"),
                                       dict(first, entry=4, player=False),
                                       dict(first, entry=5, rolled_back=True),
                                       dict(first, entry=6, confirmed_setup=False)])
    assert result["cases"] == 4 and result["confirmed"] == 1 and result["rate"] == 25
    assert result["failed"] == 2 and result["unanswered"] == 1


async def test_controller_probe_answer_and_lock(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    with pytest.raises(SourceError):
        await core.fixing.change_verified_mods(e.id, "blocked")
    calls = fake_trials(core, monkeypatch, lambda *a: False)
    run = core.library.run_trial
    def probe(*a, **kw):
        return dict(run(*a, **kw), outcome="symptom", probe=dict(cause="none-connected", ok=None, detail="no pad"))
    monkeypatch.setattr(core.library, "run_trial", probe)
    result = await core.fixing.fix_my_game(e.id, symptom="controller", mode="super_deep")
    assert len(calls) == 1 and result["reason"] == "no pad"


async def test_script_then_renderer_is_one_undo(core, tmp_path, monkeypatch):
    from test_script_repair import LOG, ERROR
    e, root = install(core, tmp_path, {"Game/UnityPlayer.dll": b"unity", "Game/main.py": b"n = xrange(3)"}, log=LOG)
    main = root / "Game/main.py"
    def probe(d, ov, n):
        assert b"xrange" in main.read_bytes()
        if b"xrange" in (d / "Game/main.py").read_bytes():
            return False, ERROR
        if ov.get("launch_args") != "-force-d3d11":
            return False, "D3D12 failed"
        return True
    calls = fake_trials(core, monkeypatch, probe)
    verdict = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert verdict["status"] == "fixed" and len(calls) >= 4, verdict.get("failures")
    assert main.read_bytes() == b"n = range(3)"
    assert core.library.get(e.id).launch_args == "-force-d3d11"
    await core.fixing.undo_fix_my_game(e.id, verdict["before"])
    assert main.read_bytes() == b"n = xrange(3)" and not core.library.get(e.id).launch_args


async def test_profile_recheck_after_runner_change(core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {"Game/UnityPlayer.dll": b"unity"})
    calls = fake_trials(core, monkeypatch, lambda *a: True)
    env = {"game": "a", "gpu": "b", "proton": "before"}
    monkeypatch.setattr(advanced, "environment", lambda *args: env.copy())
    await core.fixing.fix_my_game(e.id, mode="super_deep")
    env["proton"] = "after"
    report = await core.fixing.diagnose_game(e.id)
    assert any("Changed since" in line for line in report["facts"])
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert result["analysis"]["changes"] == ["proton"] and len(calls) == 3


async def test_late_crash_reuses_common_handler_after_menu(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    fake_trials(core, monkeypatch, lambda *a: True)
    monkeypatch.setattr(core.play, "_late_crash", lambda *a: {"played": 450})
    async def late(eid, record, symptom, step, before, lab):
        assert lab.eid == e.id and record["played"] == 450
        return dict(status="trying", applied=[], kept="gameplay", before=before)
    monkeypatch.setattr(core.investigator, "_fix_late_crash", late)
    result = await core.fixing.fix_my_game(e.id, symptom="crash_later", mode="super_deep")
    assert result["status"] == "trying"


def test_prefix_build_reinstalls_known_verbs_only(tmp_path):
    source = tmp_path / "game"
    seed = tmp_path / "stage/fresh"
    (source / "pfx").mkdir(parents=True)
    (source / "pfx/winetricks.log").write_text("corefonts\nnot_allowed\n")
    def setup(eid, folder):
        (folder / "pfx").mkdir(parents=True)
        (folder / "pfx/system.reg").touch()
        return True
    calls = []
    def install(eid, verbs, prefix, log):
        assert prefix == seed
        calls.extend(verbs)
        return 0
    library = SimpleNamespace(prefix_dir=lambda _: source, paths=SimpleNamespace(logs=tmp_path),
                              init_prefix=setup, _winetricks_into=install)
    recovery.build_prefix(library, 1, seed, ["vcrun2022"], None)
    assert calls == ["corefonts", "vcrun2022"]
