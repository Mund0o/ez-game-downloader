"""Offline examples. The scripts under test are never executed."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from ezgd.library import repair_reports, repair_state, script_repair as sr
from ezgd.library.manager import LibraryError
from ezgd.sources.base import SourceError
from test_release_fixes import core, install  # noqa: F401

ERROR = """File "main.py", line 1
NameError: name 'xrange' is not defined"""
SECOND = """File "main.py", line 2
AttributeError: 'dict' object has no attribute 'iteritems'"""
LOG = f"\n=== 2026-10-10 10:00:00 Proton\n{ERROR}\n=== exited with code 1 after 4s\n"
SOURCE = b"\xef\xbb\xbfids = xrange(9)  # secret source\r\nitems = db.iteritems()\r\n"


@pytest.fixture
def preview_build(monkeypatch):
    """Exercise the unreleased editor without unlocking it for users."""
    monkeypatch.setattr(sr, "SUPER_DEEP_READY", True)


@pytest.fixture
def entry(tmp_path):
    exe = tmp_path / "demo.exe"
    exe.write_bytes(b"MZ")
    return SimpleNamespace(executable=str(exe), install_path=str(tmp_path), id=1, added_at=5, release={})


@pytest.mark.parametrize("name,line,error,changed", [
    ("main.py", "é = xrange(9)", ERROR, "é = range(9)"),
    ("game.rpy", "    $ ids = xrange(9)", ERROR, "    $ ids = range(9)"),
    ("main.py", "ok = isinstance(label, basestring)", "NameError: name 'basestring' is not defined",
     "ok = isinstance(label, str)"),
    ("main.py", "return db.iteritems()", SECOND, "return iter(db.items())"),
    ("main.py", "from collections import Mapping as M", "ImportError: cannot import name 'Mapping' from 'collections'",
     "from collections.abc import Mapping as M"),
    ("menu.lua", "local a = unpack(items)", "attempt to call a nil value (global 'unpack')",
     "local a = table.unpack(items)"),
    ("menu.lua", "return table.unpack(items)", "attempt to call field 'unpack' (a nil value)", "return unpack(items)"),
    ("scene.js", "const b = Object.hasOwn(map, key);", "TypeError: Object.hasOwn is not a function",
     "const b = Object.prototype.hasOwnProperty.call(map, key);"),
    ("scene.gd", "var b = rad2deg(a)", 'Function "rad2deg()" not found', "var b = rad_to_deg(a)"),
    ("scene.gd", "return deg2rad(a)", 'Function "deg2rad()" not found', "return deg_to_rad(a)"),
    ("scene.gd", "var b = OS.get_ticks_msec()", "Nonexistent function 'get_ticks_msec' in base 'OS'",
     "var b = Time.get_ticks_msec()"),
])
def test_rule(entry, tmp_path, name, line, error, changed):
    (tmp_path / name).write_text(line)
    patch = sr.propose(entry, name, 1, error)
    assert patch.after.decode() == changed
    assert (tmp_path / name).read_text() == line


@pytest.mark.parametrize("name,line,expected", [
    ("test.rpy", 'play music "sound/theme.ogg"', 'play music "Sound/Theme.ogg"'),
    ("test.gd", 'var a = preload("res://sound/theme.ogg")', 'var a = preload("res://Sound/Theme.ogg")'),
    ("test.py", 'open("sound/theme.ogg", "rb")', 'open("Sound/Theme.ogg", "rb")'),
    ("test.py", 'open("sound/theme.ogg", "wb")', None),
    ("test.py", 'open("sound/theme.ogg" + ext)', None),
    ("test.lua", '-- load("sound/theme.ogg")', None),
    ("test.js", '/*\nload("sound/theme.ogg")\n*/', None),
])
def test_asset_reference(entry, tmp_path, name, line, expected):
    (tmp_path / "Sound").mkdir()
    (tmp_path / "Sound/Theme.ogg").write_bytes(b"music")
    (tmp_path / name).write_text(line)
    patch = sr.propose(entry, name, 2 if "\n" in line else 1, "FileNotFoundError")
    assert (patch.after.decode() if patch else None) == expected
    (tmp_path / "SOUND").mkdir()
    assert sr.propose(entry, name, 1, "FileNotFoundError") is None


@pytest.mark.parametrize("line", [b"xrange(1) + xrange(2)", b"if (xrange(1)", b"# xrange(1)", b"'xrange(1)'",
                                  b"print(42)", b"xrange(1)\x00", b"xrange(1)" + b" " * sr.MAX_SIZE])
def test_no_guessing(entry, tmp_path, line):
    (tmp_path / "main.py").write_bytes(line)
    assert not sr.trial_plans(entry, {"text": ERROR})


def test_paths(entry, tmp_path):
    path = tmp_path / "main.py"
    path.write_bytes(SOURCE)
    (tmp_path / "link.py").symlink_to(path)
    assert not sr.propose(entry, "link.py", 1, ERROR)
    assert not sr.propose(entry, "../main.py", 1, ERROR)
    assert not sr.propose(entry, str(path), 1, ERROR)
    (tmp_path / "hard.py").hardlink_to(path)
    assert not sr.propose(entry, "main.py", 1, ERROR)
    assert not sr.trial_plans(entry, {"text": ERROR.replace("main.py", "../main.py")})


async def preview(core, eid):
    d = await core.fixing.diagnose_game(eid)
    finding = next(f for f in d["findings"] if f["key"] == "script-patch:python-range")
    assert "xrange → range" in finding["explanation"] and "secret source" not in str(d)
    assert not any(f["key"] == "script-location" for f in d["findings"])
    report = repair_reports.share_text(d, {}, [])
    assert "main.py" not in report and "xrange" not in report
    return finding["fix"]["value"]


async def test_preview_backup_preserve_user_edits_and_undo(preview_build, core, tmp_path):
    e, root = install(core, tmp_path, {"Game/main.py": SOURCE}, log=LOG)
    path = root / "Game/main.py"
    token = await preview(core, e.id)
    with pytest.raises(SourceError):
        await core.fixing.apply_fix(e.id, "script_patch", "replace everything")
    path.write_bytes(SOURCE + b"# mine")
    with pytest.raises(SourceError):
        await core.fixing.apply_fix(e.id, "script_patch", token)
    path.write_bytes(SOURCE)
    await core.fixing.apply_fix(e.id, "script_patch", token)
    expected = SOURCE.replace(b"xrange", b"range")
    assert path.read_bytes() == expected
    assert core.fixing.repair_history(e.id)["script_undo"]
    assert path in sr.protected_paths(core.paths.data, e)
    backup, = sr.backups(core.paths.data, e.id)
    assert not backup.stat().st_mode & 0o077
    assert not repair_state.read(backup)["pending"]
    path.write_bytes(b"# player edit")
    with pytest.raises(SourceError):
        await core.fixing.undo_script_repair(e.id)
    assert path.read_bytes() == b"# player edit" and backup.exists()
    path.write_bytes(expected)
    await core.fixing.undo_script_repair(e.id)
    assert path.read_bytes() == SOURCE and not backup.exists()


async def test_recover_pending_chain(core, tmp_path):
    e, root = install(core, tmp_path, {"Game/main.py": SOURCE}, log=LOG)
    path = root / "Game/main.py"
    tx = sr.Transaction(core.paths.data, e)
    tx.add(sr.propose(e, "main.py", 1, ERROR))
    tx.add(sr.propose(e, "main.py", 2, SECOND))
    assert path.read_bytes() != SOURCE
    core.fixing._recover_script_tests()
    assert path.read_bytes() == SOURCE and not tx.path.exists()


def simulate(core, monkeypatch, path, responses):
    monkeypatch.setattr(core.brain, "installed", lambda: True)
    calls = []

    def trial(eid, cand, n, cancel, **kw):
        trial = kw["trial_entry"]
        assert path.read_bytes() == SOURCE
        calls.append((Path(trial.executable).parent / path.name).read_bytes())
        with pytest.raises(LibraryError, match="script test"):
            core.library.launch(eid, True)
        with pytest.raises(LibraryError, match="script test"):
            core.library.launch_via_steam(eid)
        response = responses[len(calls)-1]
        if response == "stop":
            cancel.set()
        menu = response in ("menu", "recurs")
        core.library.trial_evidence.setdefault(eid, {})[n] = {
            "text": ERROR if response == "recurs" else response, "extra": ""}
        return dict(cand, outcome="ran" if menu else "crashed", picture="menu" if menu else None,
                    detail="test", seconds=5)

    monkeypatch.setattr(core.library, "run_trial", trial)
    return calls


async def test_deep_two_errors_verified_and_undo(preview_build, core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {"Game/main.py": SOURCE}, log=LOG)
    path = root / "Game/main.py"
    calls = simulate(core, monkeypatch, path, [ERROR, SECOND, "menu", "menu"])
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    once = SOURCE.replace(b"xrange", b"range")
    twice = once.replace(b"db.iteritems()", b"iter(db.items())")
    assert calls == [SOURCE, once, twice, twice]
    assert result["status"] == "fixed" and path.read_bytes() == twice
    assert "main.py" not in result["share"] and "xrange" not in result["share"]
    assert core.library.script_trial is None
    await core.fixing.undo_fix_my_game(e.id, result["before"])
    assert path.read_bytes() == SOURCE


@pytest.mark.parametrize("responses", [[ERROR, "menu", "crash"], [ERROR, "recurs"], ["other"], [SECOND],
                                       ["menu"], [ERROR, "menu", SECOND], [ERROR + "\n" + SECOND]])
async def test_no_unverified_script_is_kept(preview_build, core, tmp_path, monkeypatch, responses):
    e, root = install(core, tmp_path, {"Game/main.py": SOURCE}, log=LOG)
    path = root / "Game/main.py"
    calls = simulate(core, monkeypatch, path, responses)
    core.fixing._repair_failures = []
    async with core.fixing._testing(e.id):
        expected = {sr.propose(e, "main.py", 1, ERROR).token}
        assert not await core.fixing._test_script_chain(e.id, lambda *args: None, expected)
    assert len(calls) == len(responses)
    assert core.library.script_trial is None and path.read_bytes() == SOURCE
    assert not sr.backups(core.paths.data, e.id)


async def test_deep_stop_restores(preview_build, core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {"Game/main.py": SOURCE}, log=LOG)
    path = root / "Game/main.py"
    simulate(core, monkeypatch, path, [ERROR, "stop"])
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert result["status"] == "cancelled"
    assert core.library.script_trial is None and path.read_bytes() == SOURCE
    assert not sr.backups(core.paths.data, e.id)


def test_game_absolute_path_only(entry, tmp_path):
    path = tmp_path / "main.py"
    path.write_bytes(SOURCE)
    for name in (str(path), "Z:" + str(path).replace("/", "\\"), path.as_uri()):
        assert sr.trial_plans(entry, {"text": ERROR.replace("main.py", name)})[0].name == "main.py"
    for name in ("Z:/Other/game main.py", "C:/Other/main.py", "/not/this/game/main.py", "Z:" + str(tmp_path) + "/../main.py"):
        assert not sr.trial_plans(entry, {"text": ERROR.replace("main.py", name)})


async def test_live_investigation_and_integrity_check(preview_build, core, tmp_path, monkeypatch):
    from ezgd.installation import integrity
    e, root = install(core, tmp_path, {"Game/main.py": SOURCE})
    d = await core.fixing.diagnose_game(e.id, evidence={"text": ERROR, "extra": ""})
    fx = next(f["fix"] for f in d["findings"] if f["key"].startswith("script-patch:"))
    await core.fixing.apply_fix(e.id, fx["kind"], fx["value"])
    monkeypatch.setattr(core, "_extraction_records", lambda _: [{"dest": str(root)}])

    def check(*args):
        return integrity.IntegrityReport(issues=[
            integrity.Issue(name, "damaged", 30, 20, "game.zip", str(root))
            for name in ("Game/main.py", "Game/other.py")])
    monkeypatch.setattr(integrity, "check", check)
    assert [i.rel for i in (await core.fixing.integrity_report(e.id)).issues] == ["Game/other.py"]
    await core.fixing.undo_script_repair(e.id)
    assert len((await core.fixing.integrity_report(e.id)).issues) == 2


async def test_real_launch_failure_restores_deep_edit(preview_build, core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {"Game/main.py": SOURCE}, log=LOG)
    path = root / "Game/main.py"
    simulate(core, monkeypatch, path, [ERROR, "menu", "menu"])
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert path.read_bytes() != SOURCE
    core.fixing._update_attempt(result["attempt"], "automatic", False)
    await core.play._rollback_failed_start(e.id, result["attempt"])
    assert path.read_bytes() == SOURCE and core.fixing.repair_history(e.id)["recent"][-1]["rolled_back"]


async def test_static_diagnosis_never_edits_code(core, tmp_path):
    e, root = install(core, tmp_path, {"Game/main.py": SOURCE}, log=LOG)
    await core.fixing.fix_my_game(e.id, test=False, mode="deep")
    assert (root / "Game/main.py").read_bytes() == SOURCE
    assert not sr.backups(core.paths.data, e.id)


def test_pending_multi_file_rollback_preserves_only_external_edits(entry, tmp_path):
    first = tmp_path / "main.py"
    second = tmp_path / "scene.py"
    for path in (first, second):
        path.write_bytes(SOURCE)
    tx = sr.Transaction(tmp_path / "data", entry)
    for path in (first, second):
        tx.add(sr.propose(entry, path.name, 1, ERROR))
    first.write_bytes(b"# manual edit")
    with pytest.raises(sr.PatchError, match="Preserved later edits"):
        tx.rollback()
    assert first.read_bytes() == b"# manual edit"
    assert second.read_bytes() == SOURCE and tx.path.is_file()


def test_skip_renpy_dialogue(entry, tmp_path):
    (tmp_path / "game.rpy").write_text('"""\n    $ a = xrange(2)\n"""')
    assert sr.propose(entry, "game.rpy", 2, ERROR) is None


async def test_super_deep_locked_but_recovery_available(core, tmp_path, monkeypatch):
    monkeypatch.setattr(sr, "SUPER_DEEP_READY", False)
    e, root = install(core, tmp_path, {"Game/main.py": SOURCE}, log=LOG)
    patch = sr.propose(e, "main.py", 1, ERROR)
    d = await core.fixing.diagnose_game(e.id)
    assert not any(f["key"].startswith("script-patch:") for f in d["findings"])
    assert "xrange → range" not in str(d)
    with pytest.raises(SourceError, match="work in progress"):
        await core.fixing.fix_my_game(e.id, mode="super_deep")
    with pytest.raises(SourceError, match="work in progress"):
        await core.fixing.apply_fix(e.id, "script_patch", patch.token)
    with pytest.raises(SourceError, match="work in progress"):
        await core.fixing._test_script_chain(e.id, lambda *a: None, {patch.token})
    assert (root / "Game/main.py").read_bytes() == SOURCE
    assert not sr.backups(core.paths.data, e.id)

    # A backup from an earlier build can still be restored.
    tx = sr.Transaction(core.paths.data, e)
    tx.add(patch)
    tx.keep()
    await core.fixing.undo_script_repair(e.id)
    assert (root / "Game/main.py").read_bytes() == SOURCE
