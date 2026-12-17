"""Only generated PE files, synthetic logs and simulated isolated launches."""
from types import SimpleNamespace
from pathlib import Path

from ezgd.library import investigation as inv, proton_checks as pc
from test_release_fixes import core, install  # noqa: F401
from test_runner_recovery import setup, ERROR
from test_super_deep import fake_trials
from pe_builder import build_pe


def test_same_failure_beats_graphics_noise():
    ev = dict(text=ERROR)
    first = inv.signature(ev, {})
    second = dict(text="error graphics\n" + ERROR, extra="Device removed\n")
    assert first == ("loader", "widget_runtime.dll", "126")
    assert not inv.advanced(first, inv.signature(second, {}), ev, second)
    assert inv.advanced(first, inv.signature(dict(text="Fatal error"), {}), ev, {})
    assert inv.relevance(dict(label="Compare DLLs", overrides={}), first, {}) < 0


def test_trace_does_not_store_paths():
    text = (r'004:trace:file:open L"C:\private\System32\widget.dll"' + "\n" +
            r'004:warn:module:load_dll Failed to load module L"widget.dll"; status=c0000135')
    names = pc.missing_libraries(text)
    assert names == ["widget.dll"]
    rows = pc.loader_trace(text, names)
    assert rows[0]["location"] == "system32" and rows[1]["status"] == "c0000135"
    assert "private" not in str(rows)


def test_nested_dynamic_import_cycle(tmp_path):
    exe = tmp_path / "test.exe"
    exe.write_bytes(build_pe([]))
    (tmp_path / "widget_runtime.dll").write_bytes(build_pe(["nested.dll"]))
    (tmp_path / "nested.dll").write_bytes(build_pe(["widget_runtime.dll", "msvcp140.dll"]))
    row, = pc.load_report(SimpleNamespace(executable=str(exe), install_path=str(tmp_path)), tmp_path, [], ERROR)
    assert row["dependencies"] == ["msvcp140.dll"]
    assert row["chains"][0]["chain"] == ["widget_runtime.dll", "nested.dll", "msvcp140.dll"]


async def test_fallback_reaches_mod_isolation(core, tmp_path, monkeypatch):
    eid = setup(core, tmp_path, monkeypatch)
    root = Path(core.library.get(eid).install_path)
    mod = root / "Game/Mods/addon.dll"
    mod.parent.mkdir(parents=True, exist_ok=True)
    mod.write_bytes(b"demo")
    calls = fake_trials(core, monkeypatch, lambda copy, *_: not (copy / "Game/Mods/addon.dll").exists())
    result = await core.fix_my_game(eid, mode="super_deep")
    assert result["analysis"]["conflict"] == ["Game/Mods/addon.dll"]
    assert all(c["proton_version"] == "Proton - Experimental" for c in calls)
    assert mod.is_file() and core.library.get(eid).proton_version == "Community Latest"


async def test_brain_can_pick_candidate_twenty(core, monkeypatch):
    from test_brain import downloads, case
    from ezgd.library import brain_runtime
    downloads(core, monkeypatch)
    await core.brain_control("install")
    session, _ = case()
    options = [dict(label=str(n)) for n in range(20)]

    async def request(package, archive, model, endpoint, body, *args):
        labels = body["input"][1:]
        assert len(labels) <= 8
        vecs = [[1, 0]] + [[1, 0] if label == "19" else [0, 1] for label in labels]
        return {"data": [dict(index=i, embedding=v + [0] * 382) for i, v in enumerate(vecs)]}
    monkeypatch.setattr(brain_runtime, "request", request)
    await core.brain.rank(session, options)
    assert options[0]["label"] == "19"
