"""Offline fixtures for the repair decision and recovery paths."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from ezgd.installation import integrity
from ezgd.library import diagnose, fixgen, history, repair_state
from pe_builder import build_pe
from test_diagnose_deep import diag, fake_proton, game
from test_release_fixes import core, install  # noqa: F401


def test_case_insensitive_recursive_imports(tmp_path):
    e, log = game(tmp_path, ["helper.dll"], {"HELPER.DLL": (["Second.dll"], 64),
                                            "Second.dll": (["helper.dll", "vcomp120.dll"], 64)})
    report = diag(tmp_path, e, log, fake_proton(tmp_path))
    finding = next(f for f in report["findings"] if f["key"] == "predicted-dll:vcomp120.dll")
    assert finding["fix"]["value"] == "vcrun2013"
    assert "Game.exe → HELPER.DLL → Second.dll → vcomp120.dll" in finding["evidence"]


async def test_rank_protons_by_matching_hardware(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    versions = [SimpleNamespace(name=name, path=tmp_path / name) for name in ("a", "b", "c")]
    monkeypatch.setattr(core.library, "protons", lambda: versions)
    monkeypatch.setattr(core.library, "_proton_for", lambda e: versions[0])
    drivers = repair_state.system_changes(e)["drivers"]
    old = history.Run("then", "play", {"drivers": drivers, "executable": e.executable, "proton": "c"}, 0, 900)
    monkeypatch.setattr(history, "runs", lambda _: [old])
    assert core.library.trial_candidates(e.id, [])[1]["overrides"] == {"proton_version": "c"}
    old.setup["drivers"] = ["changed"]
    assert core.library.trial_candidates(e.id, [])[1]["overrides"] == {"proton_version": "b"}


async def test_recover_missing_launch_target(core, tmp_path):
    e, root = install(core, tmp_path, {})
    target = root / "G.exe"
    Path(e.executable).rename(target)
    result = await core.fixing.fix_my_game(e.id, test=False)
    assert result["applied"] and core.library.get(e.id).executable == str(target)


def test_no_ambiguous_or_linked_launcher(tmp_path):
    root = tmp_path / "folder"
    root.mkdir()
    (tmp_path / "other.exe").write_bytes(build_pe([]))
    (root / "link.exe").symlink_to(tmp_path / "other.exe")
    entry = SimpleNamespace(title="Title", install_path=str(root))
    assert diagnose._replacement(entry) is None
    for name in ("one.exe", "two.exe"):
        (root / name).write_bytes(build_pe([]))
    assert diagnose._replacement(entry) is None


@pytest.mark.parametrize("success", [True, False])
async def test_prefix_recovery_preserves_original(core, tmp_path, monkeypatch, success):
    e, _ = install(core, tmp_path, {})
    prefix = core.library.prefix_dir(e.id)
    slot = Path("pfx/drive_c/users/steamuser/Documents/slot.sav")
    (prefix / slot).parent.mkdir(parents=True)
    (prefix / slot).write_bytes(b"save")

    def initialize(eid, path):
        (path / "pfx").mkdir(parents=True)
        for key in ("system.reg", "user.reg"):
            (path / "pfx" / key).write_text("ok" if success else "")
        return True

    monkeypatch.setattr(core.library, "init_prefix", initialize)
    if success:
        await core.fixing.apply_fix(e.id, "repair_prefix", "")
        old = next(prefix.parent.glob(prefix.name + ".old-*"))
        assert (old / slot).read_bytes() == b"save"
        assert (prefix / "pfx/system.reg").read_text() == "ok"
    else:
        from ezgd.library.manager import LibraryError
        with pytest.raises(LibraryError, match="incomplete"):
            core.library.repair_prefix(e.id)
        assert not (prefix / "pfx/system.reg").exists()
    assert (prefix / slot).read_bytes() == b"save"


def test_recovery_detects_changed_files(tmp_path):
    from test_integrity import make
    archive, dest = make(tmp_path, "zip")
    target = dest / "Game/data/level1.pak"
    target.write_bytes(b"bad")
    report = integrity.check([dict(archive=archive, dest=dest)])
    target.write_bytes(b"changed")
    assert integrity.repair(report)["failed"]
    assert target.read_bytes() == b"changed"
    report = integrity.check([dict(archive=archive, dest=dest)])
    assert integrity.repair(report)["repaired"] == 1
    assert next(dest.glob(".ezgd-backup-*/Game/data/level1.pak")).read_bytes() == b"changed"


@pytest.mark.parametrize("engine", ["Godot", "RPG Maker / NW.js", "Ren'Py", "Unity", "Unreal Engine"])
def test_engine_trials(engine, tmp_path):
    entry, _ = game(tmp_path, [])
    ctx = SimpleNamespace(entry=entry, engine=engine, exe=Path(entry.executable))
    choices = fixgen._renderers(ctx, "black_screen", [])
    assert choices and choices[0].overrides(entry)["launch_args"]
    if engine == "Unreal Engine":
        entry.launch_args = "LANG=C %command% -dx12 -language English"
        assert choices[0].overrides(entry)["launch_args"] == "LANG=C %command% -dx11 -language English"


async def test_recheck_after_dependency_repair(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    actions = []

    async def check(*args, **kwargs):
        keys = ["vcrun2013"] + (["xact"] if actions else [])
        findings = [dict(key=k, title=k, fixable=True, confidence=.95, fix=dict(kind="winetricks", value=k))
                    for k in keys]
        return dict(summary="dependencies", findings=findings)

    async def apply(eid, kind, value):
        actions.append(value)
        return "installed"

    monkeypatch.setattr(core.fixing, "diagnose_game", check)
    monkeypatch.setattr(core.fixing, "apply_fix", apply)
    await core.fixing.fix_my_game(e.id, test=False)
    assert actions == ["vcrun2013", "xact"]


@pytest.mark.parametrize("picture,expected", [("black", "black_screen"), ("frozen", "freeze"),
                                               ("loading", "loading"), ("menu", "")])
def test_inferred_symptom(picture, expected):
    from ezgd.library import repair_planner
    assert repair_planner.symptom_for([], {"picture": picture}) == expected


def test_cross_game_pattern_and_older_profile(tmp_path):
    from ezgd.library import repair_planner as planner
    e, _ = game(tmp_path, [])
    (Path(e.executable).parent / "UnityPlayer.dll").touch()
    key = planner.pattern(e, "black_screen", [])
    generated = [dict(gen_id="a"), dict(gen_id="b")]
    ranked = planner.rank_generated(generated, [dict(pattern=key, player=True, generator="b")], key)
    assert key and ranked[0]["gen_id"] == "b" and ranked[0]["effectiveness"] > 0
    profiles = {"old": dict(install=e.added_at, settings=dict(executable=e.executable), symptom="", at=1)}
    assert not planner.prior_setup(profiles, "new", [], e, "")[0]
    assert planner.prior_setup(profiles, "new", [dict(key="regression")], e, "")[0] == profiles["old"]


async def test_three_changes_and_real_failure(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    choices = [dict(label=arg, overrides=dict(launch_args=arg)) for arg in ("-dx11", "-windowed", "-nosplash")]

    async def diagnosis(*args, **kwargs):
        return dict(summary="", findings=[], suggest_diagnostic_run=False)

    def trial(eid, cand, n, cancel, **kwargs):
        ok = all(c["label"] in cand["overrides"].get("launch_args", "") for c in choices)
        return dict(cand, outcome="ran" if ok else "crashed", progress=["graphics started"],
                    picture="menu" if ok else None, detail="test", seconds=5)

    monkeypatch.setattr(core.fixing, "diagnose_game", diagnosis)
    monkeypatch.setattr(core.library, "run_trial", trial)
    monkeypatch.setattr(core.library, "trial_candidates", lambda *a, **kw: choices.copy())
    result = await core.fixing.fix_my_game(e.id)
    assert result["status"] == "fixed" and "Menu reached twice" in result["confidence"]
    assert core.library.get(e.id).launch_args
    assert core.play._matches_repair(e.id, result["attempt"])
    core.play._finish_session(e.id, 1, 4, core.play._followups())
    import asyncio
    await asyncio.gather(*list(core._soon_tasks))
    assert not core.library.get(e.id).launch_args
    assert core.fixing.repair_history(e.id)["recent"][-1]["rolled_back"]


@pytest.mark.parametrize("mode,expected", [("standard", 3), ("deep", 6)])
async def test_identical_strategy_failures(core, tmp_path, monkeypatch, mode, expected):
    e, _ = install(core, tmp_path, {})
    candidates = [dict(label=str(i), overrides={"proton_version": str(i)}) for i in range(6)]
    candidates.append(dict(label="other", overrides={"launch_args": "-windowed"}))

    def fail(eid, cand, n, cancel, **kwargs):
        return dict(cand, outcome="crashed", exit_code=1, detail="test", seconds=1)

    monkeypatch.setattr(core.library, "run_trial", fail)
    async with core.fixing._testing(e.id):
        core.fixing._attempt, core.fixing._mode, core.fixing._past_failures = "test", mode, set()
        core.fixing._resume_count, core.fixing._resume_failed, core.fixing._checkpoint_enabled = 0, set(), False
        core.fixing._repair_steps = []
        runs = await core.fixing._run_candidates(e.id, candidates, adaptive=False)
        assert len(runs) == expected + 1 and runs[-1]["label"] == "other"


@pytest.mark.parametrize("library,verb", [("msvcr80.dll", "vcrun2005"), ("dplayx.dll", "directplay"),
                                           ("dmloader.dll", "directmusic")])
def test_legacy_dependency(library, verb):
    assert diagnose._runtime_for(library)[0] == verb


def test_media_evidence(tmp_path):
    entry, _ = game(tmp_path, ["ddraw.dll", "quartz.dll", "openal32.dll"])
    ctx = SimpleNamespace(entry=entry, exe=Path(entry.executable), everything="DirectShow stream failed")
    found = {item.gen_id: item for item in fixgen._legacy_media(ctx, "no_start", [], False)}
    assert found["media:directshow"].winetricks == ["devenum", "quartz"]
    assert found["legacy:ddraw"].dll_overrides == {"ddraw": "b"}
    ctx.everything = ""
    assert [item.gen_id for item in fixgen._legacy_media(ctx, "no_sound", [], False)] == ["audio:openal"]


async def test_repair_case_and_undo(core, tmp_path):
    log = "\n=== 2026-10-10 10:00:00 Proton\nFailed to load 'Title.png'\n=== exited with code 1 after 4s\n"
    e, root = install(core, tmp_path, {"Game/title.PNG": b"image"}, log=log)
    result = await core.fixing.fix_my_game(e.id, test=False)
    assert result["applied"] and (root / "Game/Title.png").read_bytes() == b"image"
    await core.fixing.undo_last_repair(e.id)
    assert not (root / "Game/Title.png").exists()
    assert (root / "Game/title.PNG").read_bytes() == b"image"


@pytest.mark.parametrize("name", ["../Title.png", "/Title.png", "Title.exe", "Title.js", "Title.dll",
                                   "linked/Title.png", "Title.png"])
def test_ambiguous_or_unsafe_case_correction(tmp_path, name):
    from ezgd.library import game_files
    root = tmp_path / "game"
    root.mkdir()
    for filename in ("title.png", "TITLE.PNG", "title.js", "title.exe", "title.dll"):
        (root / filename).write_bytes(b"x")
    (tmp_path / "title.png").write_bytes(b"outside")
    (root / "linked").symlink_to(tmp_path)
    assert game_files.case_pair(root, name) is None


def test_only_share_after_matching_confirmation():
    from ezgd.library import crowd
    solved = [dict(attempt="case")]
    for values in ({}, dict(player=False), dict(player=True, confirmed_setup=False),
                   dict(player=True, confirmed_setup=True, rolled_back=True)):
        assert not crowd.confirmed(solved, [dict(id="case", **values)])
    assert crowd.confirmed(solved, [dict(id="case", player=True, confirmed_setup=True)]) == solved


def test_rank_one_vote_per_game_and_ignore_changed_setup():
    from ezgd.library.repair_planner import rank_generated
    generated = [dict(gen_id="a"), dict(gen_id="b"), dict(gen_id="c")]
    votes = [dict(generator="a", pattern="p", entry=1, player=True)] * 20 + [
        dict(generator="a", pattern="p", entry=1, player=False),
        dict(generator="b", pattern="p", entry=2, player=True),
        dict(generator="c", pattern="p", entry=3, player=False, confirmed_setup=False)]
    ranked = rank_generated(generated, votes, "p")
    assert [r["gen_id"] for r in ranked] == ["b", "c", "a"]
    assert ranked[-1]["verified_games"] == 1


@pytest.mark.parametrize("filename,frame", [
    ("game/scene.rpy", 'File "game/scene.rpy", line 2'),
    ("scripts/scene.py", 'File "scripts/scene.py", line 2'),
    ("scene.js", "at loadScene (scene.js:2:9)"),
    ("scene.gd", "at res://scene.gd:2"),
    ("scene.lua", "scene.lua:2:"),
    ("Assets/Scene.cs", "LoadScene (at Assets/Scene.cs:2)"),
])
async def test_log_to_script_to_asset(core, tmp_path, filename, frame):
    from ezgd.library import repair_reports
    script = b'# private\nload("Textures/Title.png") # secret source text\n'
    e, root = install(core, tmp_path, {"Game/" + filename: script, "Game/Textures/title.PNG": b"image"})
    evidence = dict(text="crash", exit_code=1, seconds=4, extra=frame + "\nFileNotFoundError")
    report = await core.fixing.diagnose_game(e.id, evidence=evidence)
    finding = next(f for f in report["findings"] if f["key"] == "script-asset")
    assert finding["evidence"][0] == filename + ":2"
    assert "secret source text" not in str(report)
    assert filename not in repair_reports.share_text(report, {}, [])
    await core.fixing.apply_fix(e.id, finding["fix"]["kind"], finding["fix"]["value"])
    assert (root / "Game/Textures/Title.png").read_bytes() == b"image"
    assert (root / "Game" / filename).read_bytes() == script


async def test_current_traceback_only_and_no_arbitrary_script_edits(core, tmp_path):
    import os
    script = b'raise Exception("confidential")\n'
    e, root = install(core, tmp_path, {"Game/start.py": script,
                                      "Game/traceback.txt": b'Traceback\nFile "start.py", line 1\nValueError'},
                      log="\n=== 2026-10-10 10:00:00 Proton\n=== exited with code 1 after 4s\n")
    log = root / "Game/traceback.txt"
    os.utime(log, (1800000000, 1800000000))
    d = await core.fixing.diagnose_game(e.id)
    finding = next(f for f in d["findings"] if f["key"] == "script-location")
    assert not finding["fix"] and "confidential" not in str(d)
    os.utime(log, (1, 1))
    assert not any(f["key"].startswith("script-") for f in (await core.fixing.diagnose_game(e.id))["findings"])


@pytest.mark.parametrize("ref", ["../other.py", "/other.py", "C:/other.py", "link.py", "other.exe", "long.py"])
def test_untrusted_script_paths(tmp_path, ref):
    from ezgd.library import game_files
    root = tmp_path / "game"
    root.mkdir()
    (tmp_path / "other.py").write_text("open('Title.png')")
    (root / "link.py").symlink_to(tmp_path / "other.py")
    (root / "other.exe").write_text("open('Title.png')")
    (root / "long.py").write_text("x" * 3000)
    ctx = SimpleNamespace(exe=root / "game.exe", entry=SimpleNamespace(install_path=str(root)),
                          run_started=0, everything=f'File "{ref}", line 1\nFileNotFoundError')
    assert not game_files.script_findings(ctx)


async def test_locked_config_is_an_explicit_choice(core, tmp_path):
    import os
    if not hasattr(os, "fchmod"):
        pytest.skip("Linux permission check")
    log = "\n=== 2026-10-10 10:00:00 Proton\nPermission denied: 'user.ini'\n=== exited with code 1 after 4s\n"
    e, root = install(core, tmp_path, {"Game/user.ini": b"locked"}, log=log)
    target = root / "Game/user.ini"
    target.chmod(0o444)
    result = await core.fixing.diagnose_game(e.id)
    fx = next(f["fix"] for f in result["findings"] if f["key"] == "read-only-config")
    assert fx["kind"] not in core.fixing.AUTO_FIX_KINDS and target.stat().st_mode & 0o777 == 0o444
    await core.fixing.apply_fix(e.id, fx["kind"], fx["value"])
    assert target.stat().st_mode & 0o777 == 0o644 and target.read_bytes() == b"locked"


async def test_menu_time_never_credits_a_success(core, tmp_path, monkeypatch):
    from ezgd.library import gameplay
    import time
    e, _ = install(core, tmp_path, {})
    watch = gameplay.Watch("check", "")
    watch.observe("Main menu", 20)
    core.play._play_checks[e.id] = watch
    pending = {str(e.id): dict(attempt="check", at=time.time())}
    monkeypatch.setattr(core.play, "_matches_repair", lambda *a: pytest.fail("menu credited as a real launch"))
    core.play._finish_session(e.id, 0, 1500, pending.copy())
    del core.play._play_checks[e.id]
    repair_state.write(core.fixing._state_file(e.id, "played"), watch.result(ended=True))
    core.play._finish_session(e.id, 0, 1500, pending.copy())
