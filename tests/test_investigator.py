"""The investigator's rules (ezgd/core/investigator.py): which changes may be tested at all, and what happens to a fix
on trial for a crash while playing. Following real errors is tested in test_tracer.py and test_crashes.py."""

from types import SimpleNamespace

import pytest

from ezgd.library import tracer
from test_release_fixes import core, install  # noqa: F401 — the shared AppCore fixture


def finding(key, kind, value, confidence=0.8, label="Apply"):
    return {"key": key, "title": key.title(), "confidence": confidence,
            "fix": {"kind": kind, "value": value, "label": label}}


def test_what_a_finding_may_change_in_a_test(core, tmp_path):  # noqa: F811
    e, _ = install(core, tmp_path, {})
    calm, wine = SimpleNamespace(unimplemented=[]), SimpleNamespace(unimplemented=["x.dll.Foo"])
    d = {"findings": [finding("args", "add_args", "-dx11", label="Use DirectX 11"),
                      finding("weak", "add_args", "-windowed", confidence=0.5),        # not sure enough
                      finding("net", "winetricks", "dotnet48"),                         # far too slow for a test
                      finding("files", "repair_files", "x"),                             # repaired for real instead
                      finding("other", "proton", "GE-Proton9-1")]}                       # only when Wine is to blame
    out = core.investigator._finding_suspects(e.id, d, calm)
    assert [x.key for x in out] == ["finding:args"] and out[0].title == "Use DirectX 11"
    keys = {x.key for x in core.investigator._finding_suspects(e.id, d, wine)}
    assert "finding:net" not in keys and "finding:files" not in keys


def test_the_last_good_run_is_kept_per_game_and_damage_is_no_obstacle(core, tmp_path):  # noqa: F811
    e, _ = install(core, tmp_path, {})
    inv = core.investigator
    assert inv._load_good_run(e.id) is None
    t = tracer.trace("Proton: GE\n", tmp_path / "Game.exe", exit_code=None, seconds=45, ran=True)
    inv._save_good_run(e.id, t)
    assert isinstance(inv._load_good_run(e.id), dict) and inv._load_good_run(e.id + 1) is None
    inv._good_run_path(e.id).write_text("cut sh")
    assert inv._load_good_run(e.id) is None


async def test_other_layer_versions_only_for_a_crash_in_a_layer(core, tmp_path, monkeypatch):  # noqa: F811
    e, _ = install(core, tmp_path, {})
    asked = []

    async def offline(url, **_k):
        asked.append(url)
        raise OSError("offline")
    monkeypatch.setattr(core.fetcher, "get", offline)
    monkeypatch.setattr(core.library, "_proton_for", lambda _e: SimpleNamespace(name="GE", path=str(tmp_path)))
    assert await core.investigator.layer_variants(e.id, "game.dll") == [] and asked == []
    assert await core.investigator.layer_variants(e.id, "d3d11.dll") == [] and len(asked) == 1   # offline: no idea, no error
    monkeypatch.setattr(core.library, "_proton_for", lambda _e: None)
    assert await core.investigator.layer_variants(e.id, "d3d11.dll") == [] and len(asked) == 1


def test_the_report_can_be_read_later(core, tmp_path):  # noqa: F811
    e, _ = install(core, tmp_path, {})
    from pathlib import Path
    p = Path(core.investigator._write_report(e.id, ["[Step] one", "[Step] two"]))
    assert p.parent.name == "reports" and p.read_text().endswith("[Step] one\n[Step] two\n") and e.title in p.read_text()


@pytest.fixture
def on_trial(core, tmp_path, monkeypatch):  # noqa: F811
    """A game that crashed 25 minutes in: -dx11 is on trial, -windowed is the next idea."""
    e, _ = install(core, tmp_path, {})
    before = {"at": 1.0, "launch_args": "", "compat": dict(e.compat), "proton_version": e.proton_version,
              "executable": e.executable}
    core.library.update(e.id, launch_args="-dx11")

    def idea(args):
        return {"key": args, "title": f"Use {args}", "overrides": {"launch_args": args}, "gen_id": "", "fix": None}
    trial = {"what": ["Use -dx11"], "keys": ["trial:-dx11"], "at": 1.0, "attempt": None, "crash_after": 1500,
             "kind": "crash", "before": before, "current": idea("-dx11"), "queue": [idea("-windowed")], "record": None}
    core.play._write_followups({str(e.id): trial})
    outcomes, said = [], []
    monkeypatch.setattr(core.play, "_record_outcome", lambda _t, worked, what, *a: outcomes.append((what[0], worked)))
    core.set_emitter(lambda n, p: said.append(p[0]) if n == "notify" else None)
    return SimpleNamespace(e=e, trial=trial, outcomes=outcomes, said=said)


CRASH = {"kind": "crash", "played": 1440}


async def judge(core, t, rec, played):  # noqa: F811
    p = core.play._followups()[str(t.e.id)]
    await core.investigator._judge_trial_fix(t.e.id, core.library.get(t.e.id), rec, played, p)
    return core.play._followups().get(str(t.e.id))


async def test_the_same_crash_sets_the_next_idea(core, on_trial):  # noqa: F811
    p = await judge(core, on_trial, CRASH, 1440)
    assert core.library.get(on_trial.e.id).launch_args == "-windowed" and p["current"]["key"] == "-windowed"
    assert p["queue"] == [] and p["crash_after"] == 1440 and on_trial.outcomes == [("Use -dx11", False)]
    assert await judge(core, on_trial, CRASH, 1440) is None                       # … and none is left
    assert core.library.get(on_trial.e.id).launch_args == "" and on_trial.said[-1] == "Still crashing"


@pytest.mark.parametrize("played, kept", [(1500, False), (2099, False), (2250, True)])
async def test_well_past_the_old_crash_time_it_is_kept(core, on_trial, played, kept):  # noqa: F811
    p = await judge(core, on_trial, None, played)
    assert (p is None) is kept and core.library.get(on_trial.e.id).launch_args == "-dx11"
    assert on_trial.outcomes == ([("Use -dx11", True)] if kept else [])


async def test_a_next_idea_that_cannot_be_set_is_never_credited(core, on_trial, monkeypatch):  # noqa: F811
    """-dx11 was undone and -windowed not set: a long session afterwards says nothing about either."""
    async def broken(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(core.fixing, "apply_trial", broken)
    p = await judge(core, on_trial, CRASH, 1440)
    assert core.library.get(on_trial.e.id).launch_args == "" and on_trial.said[-1] == "Repair stopped"
    assert p is None
