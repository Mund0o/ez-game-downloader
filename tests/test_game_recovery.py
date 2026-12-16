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
    result = await core.fix_my_game(e.id, test=False)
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
        await core.apply_fix(e.id, "repair_prefix", "")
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

    monkeypatch.setattr(core, "diagnose_game", check)
    monkeypatch.setattr(core, "apply_fix", apply)
    await core.fix_my_game(e.id, test=False)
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
    assert key and planner.rank_generated(generated, [dict(pattern=key, player=True, generator="b")], key)[0] == generated[1]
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

    monkeypatch.setattr(core, "diagnose_game", diagnosis)
    monkeypatch.setattr(core.library, "run_trial", trial)
    monkeypatch.setattr(core.library, "trial_candidates", lambda *a, **kw: choices.copy())
    result = await core.fix_my_game(e.id)
    assert result["status"] == "fixed" and "Menu reached twice" in result["confidence"]
    assert core.library.get(e.id).launch_args
    assert core._matches_repair(e.id, result["attempt"])
    core._finish_session(e.id, 1, 4, core._followups())
    import asyncio
    await asyncio.gather(*list(core._soon_tasks))
    assert not core.library.get(e.id).launch_args
    assert core.repair_history(e.id)["recent"][-1]["rolled_back"]


@pytest.mark.parametrize("mode,expected", [("standard", 3), ("deep", 6)])
async def test_identical_strategy_failures(core, tmp_path, monkeypatch, mode, expected):
    e, _ = install(core, tmp_path, {})
    candidates = [dict(label=str(i), overrides={"proton_version": str(i)}) for i in range(6)]
    candidates.append(dict(label="other", overrides={"launch_args": "-windowed"}))

    def fail(eid, cand, n, cancel, **kwargs):
        return dict(cand, outcome="crashed", exit_code=1, detail="test", seconds=1)

    monkeypatch.setattr(core.library, "run_trial", fail)
    async with core._testing(e.id):
        core._attempt, core._mode, core._past_failures = "test", mode, set()
        core._resume_count, core._resume_failed, core._checkpoint_enabled = 0, set(), False
        core._repair_steps = []
        runs = await core._run_candidates(e.id, candidates, adaptive=False)
        assert len(runs) == expected + 1 and runs[-1]["label"] == "other"
