"""Offline Super Deep checks. No installed games, Proton runners or vendor services."""
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from ezgd.library import script_repair as sr, trial_lab as lab
from ezgd.library.super_deep import Limits, Session
from test_release_fixes import core, install  # noqa: F401


@pytest.fixture
def entry(tmp_path):
    root = tmp_path / "game"
    root.mkdir()
    exe = root / "start.exe"
    exe.write_bytes(b"MZ")
    return SimpleNamespace(install_path=str(root), executable=str(exe))


def test_disposable_copy(entry, tmp_path):
    scratch = tmp_path / "scratch"
    with lab.installation(entry, scratch) as trial:
        exe = Path(trial.executable)
        assert not exe.samefile(entry.executable)
        exe.write_bytes(b"changed")
    assert not exe.exists() and Path(entry.executable).read_bytes() == b"MZ"
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(InterruptedError), lab.installation(entry, scratch, cancel):
        pytest.fail("Launched after cancel")
    (Path(entry.install_path) / "link").symlink_to(tmp_path)
    with pytest.raises(ValueError), lab.installation(entry, scratch):
        pytest.fail("Followed a link")
    assert not list(scratch.iterdir())


def test_archived_hash_same_length(entry, tmp_path):
    archive = tmp_path / "test.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("start.exe", b"AB")
        z.writestr("save.sav", b"data")
    records = [dict(dest=entry.install_path, archive=str(archive))]
    checked, changes, _ = lab.references(entry, records, None, None, None, tmp_path / "scratch")
    assert checked == 1 and list(changes) == ["start.exe"]
    assert Path(entry.executable).read_bytes() == b"MZ"


async def test_simplify_interacting_causes():
    async def test(parts):
        return "b" in parts and "e" in parts
    assert await lab.minimize("abcdef", test) == ["b", "e"]


def test_regression_and_timeline():
    ok = dict(outcome="ran", picture="menu")
    bad = dict(outcome="crashed")
    assert lab.regression([("Proton 10.0-1", bad), ("Proton 9.0-2", ok),
                           ("Proton 9.0-3", dict(bad, comparable=False))]) == [("Proton 9.0-2", "Proton 10.0-1")]
    dump = SimpleNamespace(mtime=7, module=None, code=42)
    timeline = lab.timeline(dict(text="12:00:06 fatal error", extra="12:00:04 Script Error",
                                 graphics="12:00:02 VK_ERROR_DEVICE_LOST"), [dump])
    assert [x[1] for x in timeline if x[1] != "Dump"] == ["Graphics", "Engine", "Wine"]
    assert len(timeline) == 4


def fake_trials(core, monkeypatch, outcome):
    monkeypatch.setattr(sr, "SUPER_DEEP_READY", True)
    monkeypatch.setattr(core.brain, "installed", lambda: True)
    calls = []

    def trial(eid, cand, n, cancel, trial_entry, **kw):
        assert trial_entry.install_path != core.library.get(eid).install_path
        calls.append(cand["overrides"])
        result = outcome(Path(trial_entry.install_path), cand["overrides"], len(calls))
        passed, text = result if isinstance(result, tuple) else (result, "observed")
        core.library.trial_evidence.setdefault(eid, {})[n] = dict(text=text, extra="")
        return dict(cand, outcome="ran" if passed else "crashed", picture="menu" if passed else None,
                    seconds=4, detail="sample", comparable=True)

    monkeypatch.setattr(core.library, "run_trial", trial)
    return calls


async def test_plugin_search_only_on_copy(core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {f"Game/Mods/{name}.dll": b"mod" for name in "abcde"})
    fake_trials(core, monkeypatch, lambda d, *_: not (d / "Game/Mods/d.dll").exists())
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert result["analysis"]["conflict"] == ["Game/Mods/d.dll"]
    assert (root / "Game/Mods/d.dll").exists()
    assert not list((core.paths.data / "diagnosis/lab").iterdir())


def test_limits():
    for options in (dict(launches=100), dict(edits=0), dict(confirmations=1)):
        with pytest.raises(ValueError):
            Limits(**options)


@pytest.mark.parametrize("file,line,error,replacement", [
    ("a.lua", "return math.mod(a,b)", "attempt to call a nil value (field 'mod')", "math.fmod"),
    ("a.js", "return Number.parseInt(x)", "TypeError: Number.parseInt is not a function", "parseInt"),
    ("a.gd", "var x = stepify(a,b)", 'Function "stepify()" not found', "snapped"),
    ("a.rpy", "$ a = time.clock()", "AttributeError: module 'time' has no attribute 'clock'", "time.perf_counter"),
])
def test_compatibility(entry, file, line, error, replacement):
    (Path(entry.install_path) / file).write_text(line)
    assert sr.propose(entry, file, 1, error).new == replacement
    assert not sr.propose(entry, file, 1, "another error")


def test_follow_import(entry):
    root = Path(entry.install_path)
    (root / "art.py").write_bytes(b'LOGO = "logo.png"\r\n')
    (root / "Logo.png").write_bytes(b"picture")
    (root / "main.py").write_text("from art import LOGO\nload(LOGO)")
    error = "No such file or directory: 'logo.png'"
    patch = sr.propose(entry, "main.py", 2, error)
    assert patch.after == b'LOGO = "Logo.png"\r\n' and patch.trigger == "main.py:2"
    (root / "art.py").write_text('LOGO = "logo.png"\nLOGO = "overridden"')
    assert not sr.propose(entry, "main.py", 2, error)


async def test_recover_preferences(core, tmp_path, monkeypatch):
    old = b'{"width":0,"volume":12}'
    e, root = install(core, tmp_path, {"Game/settings.json": old})
    target = root / "Game/settings.json"
    archive = tmp_path / "settings.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.write(root / "Game/Game.exe", "Game/Game.exe")
        z.writestr("Game/settings.json", b'{"width":1280,"volume":50}')
    monkeypatch.setattr(core, "_extraction_records", lambda _: [dict(dest=str(root), archive=str(archive))])

    def outcome(directory, *args):
        assert target.read_bytes() == old
        return (False, "Invalid width in settings.json") if (directory / "Game/settings.json").read_bytes() == old else True

    calls = fake_trials(core, monkeypatch, outcome)
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert result["status"] == "fixed" and len(calls) == 3
    assert "1280" in target.read_text() and '"volume": 12' in target.read_text()
    sr.restore(sr.backups(core.paths.data, e.id)[0], core.library.get(e.id))
    assert target.read_bytes() == old


def test_refuse_unknown_config(entry):
    from ezgd.library.engine_repairs import reconstruct
    assert not reconstruct("settings.ini", b"[audio]\nkey=abc", b"[audio]\nvolume=10")
    assert not reconstruct("settings.json", b"{}", b'{"command":"danger"}')


def test_native_symbols_and_architecture(entry, tmp_path):
    import struct
    from pe_builder import build_pe
    from ezgd.library import proton_checks
    from ezgd.platform import pe
    image = bytearray(build_pe(["kernel32.dll", "msvcr120.dll"], bits=32))
    struct.pack_into("<I", image, 0x400, 0x1100)
    struct.pack_into("<I", image, 0x500, 0x1120)
    image[0x522:0x529] = b"Launch\0"
    Path(entry.executable).write_bytes(image)
    assert not pe.read_pe(Path(entry.executable)).functions
    assert pe.read_pe(Path(entry.executable), symbols=True).functions["kernel32.dll"] == {"Launch"}
    exports = bytearray(build_pe([], bits=32))
    struct.pack_into("<II", exports, 0x40 + 24 + 96, 0x1100, 80)
    struct.pack_into("<III", exports, 0x518, 1, 0, 0x1140)
    struct.pack_into("<I", exports, 0x540, 0x1150)
    exports[0x550:0x555] = b"Open\0"
    folder = tmp_path / "pfx/drive_c/windows/syswow64"
    folder.mkdir(parents=True)
    (folder / "kernel32.dll").write_bytes(exports)
    (folder / "msvcr120.dll").write_bytes(build_pe([]))
    report = proton_checks.scan(entry, tmp_path, None, "unimplemented function kernel32.Launch")
    assert report["api_gaps"][0]["function"] == "Launch"
    assert report["runtime"][0]["bits"] == 32
    assert proton_checks.runtimes(report)["overrides"]["winetricks"] == ["vcrun2013"]
    (folder / "msvcr120.dll").write_bytes(exports)
    assert not proton_checks.scan(entry, tmp_path, None, "")["runtime"]


def test_custom_tool_pin_and_graphics(tmp_path):
    from ezgd.library import proton_checks as pc
    from ezgd.platform.steam import ProtonInstall
    tool = ProtonInstall("custom", tmp_path)
    tool.script.write_bytes(b"fake")
    library = SimpleNamespace(steam_root=lambda: None)
    assert not pc.allowed(library, tool, {}, None)
    pins = {"custom": pc.fingerprint(tool)}
    assert pc.allowed(library, tool, pins, None)
    (tmp_path / "wine").write_bytes(b"changed")
    assert not pc.allowed(library, tool, pins, None)
    env = pc.logging_env(tmp_path)
    Path(env["VKD3D_LOG_FILE"]).write_text("VK_ERROR_DEVICE_LOST")
    (tmp_path / "game_dxgi.log").write_text("DXGI_ERROR_DEVICE_HUNG")
    (tmp_path / "other.log").symlink_to(tool.script)
    data = pc.graphics_logs(tmp_path)
    assert "DEVICE_LOST" in data and "DEVICE_HUNG" in data and "fake" not in data


async def test_engine_trial(core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {"Game/UnityPlayer.dll": b"unity"})
    def outcome(directory, ov, i):
        return (True if ov.get("launch_args") == "-force-d3d11" else (False, "D3D12 failed"))
    calls = fake_trials(core, monkeypatch, outcome)
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert result["status"] == "fixed", result.get("failures")
    assert len(calls) == 3 and core.library.get(e.id).launch_args == "-force-d3d11"


def test_advanced_trends_stop_at_twenty_minutes():
    from ezgd.library.gameplay import Watch, WINDOW
    watch = Watch("id", "", 100, advanced=True, previous_crash=True)
    watch.entered(40, "player")
    for sec in range(0, WINDOW + 1, 30):
        watch.track(sec, 1024 + sec, {"at": 101 + sec, "fps": 90 - sec / 20})
    watch.pad.pad_losses = 2
    result = watch.result(True, True)
    assert {"controller-interruption", "memory-growth", "fps-drop", "recurring-crash"} <= set(result["issues"])
    assert result["disconnects"] == 2 and len(result["trend"]) == 41
    watch = Watch("id", "", 100, advanced=True)
    for sec in range(0, 600, 30):
        watch.track(sec, 500, {"at": 10, "fps": 100 - sec / 10})
    assert not watch.result()["issues"]


async def test_intermittent_requires_four_passes(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {"Game/UnityPlayer.dll": b"unity"})
    def outcome(directory, ov, n):
        return True if n == 1 or ov.get("launch_args") else (False, "D3D12 failed")
    calls = fake_trials(core, monkeypatch, outcome)
    result = await core.fixing.fix_my_game(e.id, symptom="crash_later", mode="super_deep")
    assert result["status"] == "trying"
    assert len(calls) == 6 and calls[0] == calls[1] == {}
    assert {"passes": 4, "tests": 4} in result["analysis"]["reliability"].values()


async def test_update_rechecks_existing_profile(core, tmp_path, monkeypatch):
    e, root = install(core, tmp_path, {"Game/UnityPlayer.dll": b"unity"})
    calls = fake_trials(core, monkeypatch, lambda d, ov, n: True if n > 1 else (False, "D3D12 failed"))
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert result["status"] == "fixed" and "scope" not in result
    await core.fixing.record_outcome(e.id, True, attempt=result["attempt"])
    exe = root / "Game/Game.exe"
    exe.write_bytes(exe.read_bytes() + b"updated")
    again = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert again["analysis"]["profile"] == "changed build, retesting"
    assert len(calls) == 5 and calls[-2:] == [{}, {}]


async def test_reduction_keeps_player_settings(core, tmp_path, monkeypatch):
    e, _ = install(core, tmp_path, {})
    monkeypatch.setattr(sr, "SUPER_DEEP_READY", True)
    config = e.compat_config.to_dict()
    config["options"] = ["wined3d"]
    core.library.update(e.id, compat=config)
    session = Session(core, core.library.get(e.id), lambda *a: None)
    async def check(label, ov):
        assert "wined3d" in ov["compat"]["options"]
        return dict(outcome="ran", picture="menu" if "no_esync" in ov["compat"]["options"] else "black")
    monkeypatch.setattr(session, "test", check)
    config["options"] += ["no_fsync", "no_esync"]
    smaller = await session.reduce_setup({"compat": config})
    assert smaller["compat"]["options"] == ["wined3d", "no_esync"]


def test_verified_rates_require_signature_and_threshold(tmp_path):
    import base64
    import json
    from test_crowd import FakeServer
    from ezgd.library import crowd
    server = FakeServer()
    path = tmp_path / "knowledge"
    key = crowd.scope("hash", "1", {"gpus": [{"vendor": "amd"}]}, "freeze", "candidate")
    row = dict(scope=key, player=False, confirmed_setup=True, id="id", title="secret")
    votes, ids = crowd.votes([dict(row, player=True), row], set())
    assert votes == [{"scope": key, "passed": False}]
    assert not crowd.votes([row], set(ids))[0]
    assert not crowd.votes([dict(row, confirmed_setup=False)], set())[0]
    doc = json.dumps(dict(v=1, rates=[dict(scope=key, passed=4, total=5),
                                      dict(scope="a"*64, passed=3, total=4)]))
    path.write_text(json.dumps({"doc": doc, "sig": base64.b64encode(server.signer.sign(doc.encode())).decode()}))
    assert crowd.signed_rates(path, server.sign) == {key: (4, 5)}
    path.write_text(path.read_text().replace('"v', '"x'))
    assert not crowd.signed_rates(path, server.sign)


def test_release_access_and_safety(core, tmp_path):
    from ezgd.library.super_deep import safe_args
    assert sr.SUPER_DEEP_READY is True
    assert not core.settings.settings.share_super_deep_outcomes
    assert safe_args("PROTON_USE_WINED3D=1 %command% -windowed")
    assert not safe_args("bash %command%")
    assert not safe_args("sh -c /tmp/program")
    assert not safe_args("LD_PRELOAD=abc %command%")


async def test_regression_search_includes_intermediate_versions(core, tmp_path, monkeypatch):
    from ezgd.library import repair_state
    e, _ = install(core, tmp_path, {})
    monkeypatch.setattr(sr, "SUPER_DEEP_READY", True)
    session = Session(core, core.library.get(e.id), lambda *a: None)
    async def check(label, ov):
        session.used += 1
        return (dict(outcome="ran", picture="menu") if lab.version(ov["proton_version"])[0] <= 8
                else dict(outcome="crashed"))
    monkeypatch.setattr(session, "test", check)
    rows = [("Proton 10.0", {"outcome": "crashed"}), ("Proton 6.0", {"outcome": "ran", "picture": "menu"})]
    options = [{"proton_version": f"Proton {n}.0"} for n in range(6, 10)]
    await session.narrow_regression(rows, {repair_state.digest(o): dict(overrides=o) for o in options})
    assert lab.regression(rows) == [("Proton 8.0", "Proton 9.0")]


@pytest.mark.parametrize("edits", [3, 4])
async def test_four_stage_repair_is_all_or_nothing(core, tmp_path, monkeypatch, edits):
    from test_script_repair import LOG
    from ezgd.library import repair_state
    script = b"items = xrange(4)\n" * 4
    e, root = install(core, tmp_path, {"Game/main.py": script}, log=LOG)
    repair_state.write(core.paths.data / "diagnosis/super-deep.json", {"edits": edits})
    original = root / "Game/main.py"

    def outcome(directory, ov, n):
        assert original.read_bytes() == script
        for line, value in enumerate((directory / "Game/main.py").read_bytes().splitlines(), 1):
            if b"xrange" in value:
                return False, f'File "main.py", line {line}\nNameError: name \'xrange\' is not defined'
        return True

    fake_trials(core, monkeypatch, outcome)
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    if edits == 3:
        assert result["status"] == "not_fixed"
        assert not sr.backups(core.paths.data, e.id)
    else:
        assert result["status"] == "fixed" and b"xrange" not in original.read_bytes()
        await core.fixing.undo_fix_my_game(e.id, result["before"])
    assert original.read_bytes() == script


def test_midnight_logs_are_ordered():
    events = lab.timeline({"text": "23:59:59 fatal error", "extra": "00:00:01 Script Error"})
    assert [e[1] for e in events] == ["Wine", "Engine"]
