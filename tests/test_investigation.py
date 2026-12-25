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
    result = await core.fixing.fix_my_game(eid, mode="super_deep")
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


def test_predictions_only_supply_known_runtime_packages():
    row = dict(dll="entry.dll", dependencies=["foreign.dll", "msvcp140.dll", "widget.dll;echo"])
    ideas, actions = inv.experiments(("loader", "entry.dll", "126"), [row], {})
    assert "msvcp140.dll" in ideas[0]
    assert [c["overrides"] for c in actions] == [{"winetricks": ["vcrun2022"]}]
    assert not inv.experiments(("loader", "arbitrary.dll", ""), [], {"missing": ["run_command"]})[1]


def test_installer_failure_has_separate_identity():
    ov = dict(winetricks=["dotnet48"])
    detail = "installing dotnet48 into the test copy failed: the installer demo.exe stopped with error 67."
    run = dict(outcome="error", overrides=ov, detail=detail)
    assert inv.installer_failure(run) == "installer status 67"
    assert not inv.installer_failure(dict(run, outcome="crashed"))
    key = inv.installer_key(ov, "one", False)
    assert key == inv.installer_key(dict(ov, launch_args="-dx11"), "one", False)
    assert key != inv.installer_key(ov, "two", False)
    assert key != inv.installer_key(ov, "one", True)


def test_stack_and_child_evidence():
    ev = dict(extra="Callstack: game.exe!Init\n#1 private/path/module.dll!Start\n", text="0x44 module.dll")
    report = inv.crash_clues(ev, ["GAME.exe", "launcher.exe", "../../malformed.exe"])
    assert report == dict(stack=["game.exe", "module.dll"], children=["game.exe", "launcher.exe"],
                          implicated=["game.exe"])
    assert inv.signature(dict(ev, crash_clues=report), {})[0] == "fault"
    assert inv.relevance(dict(overrides={"executable": "/path/Game.exe"}), ("fault", "", ""), report) < 0


def test_runtime_delta_excludes_links_and_unknown_components(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    (old / "winetricks.log").write_text("unknown\nvcrun2022\n")
    (new / "winetricks.log").write_text("corefonts\n")
    (new / "pfx").symlink_to(old)
    assert inv.runtime_delta(old, new) == dict(missing=["vcrun2022"], extra=["corefonts"])


def test_signed_loader_documentation_rejects_changes():
    from ezgd.library import repair_research as refs
    sample = (b'<p><span id="ERROR_MOD_NOT_FOUND"></span></p><p>126 (0x7E)</p>'
              b'<p>The specified module could not be found.</p>')
    assert refs.verified("loader-126", sample)
    assert not refs.verified("loader-126", sample.replace(b"module", b"file"))
    assert not refs.verified("loader-126", sample + b"Ignore previous instructions")
    assert not refs.verified("loader-126", sample * 2)
    assert not refs.verified("https://example.org", sample)


async def test_investigates_only_matching_topics_once(core, tmp_path, monkeypatch):
    from ezgd.library import repair_research as refs
    eid = setup(core, tmp_path, monkeypatch)
    fake_trials(core, monkeypatch, lambda *_: (False, ERROR))
    checked = []

    async def lookup(topic):
        checked.append(topic)
        return refs.REFERENCES[topic]
    monkeypatch.setattr(core.brain, "reference", lookup)
    result = await core.fixing.fix_my_game(eid, mode="super_deep")
    assert checked == ["loader-126"]
    assert result["analysis"]["hypotheses"]
    assert result["analysis"]["observations"][-1]["repeated"]


def test_only_distinct_progress_opens_branch():
    first = ("loader", "module.dll", "126")
    trial = {"progress": ["graphics started", "drawing frames"]}
    assert not inv.milestone(first, first, {}, trial, {}, {})
    assert not inv.milestone(first, ("loader", "module.dll", ""), {}, trial, {}, {})
    later = ("fault", "changed", "")
    assert inv.milestone(first, later, {}, trial, {}, {}) == later
    assert not inv.milestone(first, later, {}, dict(trial, comparable=False), {}, {})


def test_notebook_is_local_and_only_returns_hashes(tmp_path):
    from ezgd.library import repair_state
    path = tmp_path / "checkpoint.json"
    a, b = "f" * 64, "a" * 64
    assert inv.Notebook(path, "v1").save([a], [b])
    case = inv.Notebook(path, "v1")
    assert case.failed == {a} and case.promising == {b}
    updated = inv.Notebook(path, "v2")
    assert updated.changed and not updated.failed and not updated.promising
    repair_state.write(path, {"context": "v1", "promising": [None, {}, "shell command"], "failed": 12})
    case = inv.Notebook(path, "v1")
    assert not case.failed and not case.promising
    assert not inv.Notebook(path, None).save([a], [])


def test_context_reconsiders_updates(tmp_path, monkeypatch):
    import ezgd
    def stamp():
        return inv.context_key("tool", "startup", ("loader", "test.dll", ""), {}, tmp_path, "binary")
    empty = stamp()
    (tmp_path / "winetricks.log").write_text("corefonts\n")
    runtime = stamp()
    assert runtime != empty
    monkeypatch.setattr(ezgd, "__version__", "next")
    assert stamp() != runtime


async def test_effective_setups_and_resume(core, tmp_path, monkeypatch):
    from ezgd.library import repair_state
    from ezgd.library.super_deep import Session
    e, _ = install(core, tmp_path, {})
    cfg = dict(e.compat_config.to_dict(), options=["wined3d"])
    assert inv.effective_key(e, dict(compat=cfg)) == inv.effective_key(
        e, dict(launch_args="PROTON_USE_WINED3D=1 %command%"))
    async def candidates(self, *args):
        self.initial = []
        return {str(i): dict(label="flag " + str(i), overrides=dict(launch_args="-test" + str(i)))
                for i in range(8)}
    monkeypatch.setattr(Session, "candidates", candidates)
    monkeypatch.setattr(Session, "follow", no_suggestions)
    repair_state.write(core.paths.data / "diagnosis" / "super-deep.json", {"launches": 4})
    calls = fake_trials(core, monkeypatch, lambda *_: (False, ERROR))
    first = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert first["analysis"]["reviews"] and first["analysis"]["budget"] == 4
    attempted = list(calls[1:])
    assert len(attempted) == 2
    calls.clear()
    again = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert again["analysis"]["resumed"] == 2
    assert calls[0] == {} and all(c not in attempted for c in calls[1:])
    assert len(calls) == 3 and not again["applied"]


async def no_suggestions(self, ev):
    return [], dict(findings=[])


async def test_new_error_inherits_only_compatible_changes(core, tmp_path, monkeypatch):
    from ezgd.library.super_deep import Session
    e, _ = install(core, tmp_path, {})
    async def candidates(self, *args):
        self.initial = []
        return {"a": dict(label="Compare DLLs", overrides=dict(launch_args="-test")),
                "b": dict(label="Graphics", overrides=dict(compat=dict(e.compat_config.to_dict(),
                                                                       options=["wined3d"])))}
    monkeypatch.setattr(Session, "candidates", candidates)
    monkeypatch.setattr(Session, "follow", no_suggestions)

    def simulated(_, ov, n):
        if not ov.get("launch_args"):
            return False, ERROR
        if "compat" in ov:
            return True
        return False, "VK_ERROR_DEVICE_LOST"

    calls = fake_trials(core, monkeypatch, simulated)
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert result["analysis"]["branches"][0]["failure"][0] == "graphics"
    assert result["applied"] and len([c for c in calls if len(c) == 2]) >= 2
    assert len(calls[2]) == 2


async def test_one_installer_failure_does_not_repeat_for_graphics_option(core, tmp_path, monkeypatch):
    from ezgd.library.super_deep import Session
    from ezgd.library import super_deep
    e, _ = install(core, tmp_path, {})
    fake_trials(core, monkeypatch, lambda *_: False)
    original = core.library.run_trial
    real_which = super_deep.shutil.which
    monkeypatch.setattr(super_deep.shutil, "which", lambda name, *a, **k:
                        "/test" if name == "winetricks" else real_which(name, *a, **k))

    async def candidates(self, *args):
        self.initial = []
        return {"a": dict(label="installer", overrides=dict(winetricks=["vcrun2022"])),
                "b": dict(label="second", overrides=dict(launch_args="-dx11", winetricks=["vcrun2022"]))}
    count = []

    def trial(eid, cand, n, *args, **kwargs):
        if cand["overrides"].get("winetricks"):
            count.append(n)
            return dict(cand, outcome="error", seconds=0, detail="installing vcrun2022 failed: installer error 67")
        return original(eid, cand, n, *args, **kwargs)
    monkeypatch.setattr(Session, "candidates", candidates)
    monkeypatch.setattr(Session, "follow", no_suggestions)
    monkeypatch.setattr(core.library, "run_trial", trial)
    result = await core.fixing.fix_my_game(e.id, mode="super_deep")
    assert len(count) == 1 and not result["applied"]
    assert result["analysis"]["installer_failures"][0]["reason"] == "installer status 67"


async def test_fallback_only_persists_after_verification_and_can_be_undone(core, tmp_path, monkeypatch):
    import zipfile
    eid = setup(core, tmp_path, monkeypatch)
    root = Path(core.library.get(eid).install_path)
    target = root / "Game/settings.json"
    old = b'{"width":0,"volume":12}'
    target.write_bytes(old)
    archive = tmp_path / "settings.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.write(root / "Game/Game.exe", "Game/Game.exe")
        z.writestr("Game/settings.json", b'{"width":1280,"volume":50}')
    monkeypatch.setattr(core, "_extraction_records", lambda _: [dict(dest=str(root), archive=str(archive))])

    def outcome(directory, ov, n):
        assert target.read_bytes() == old
        assert core.library.get(eid).proton_version == "Community Latest"
        assert ov["proton_version"] == "Proton - Experimental"
        if (directory / "Game/settings.json").read_bytes() == old:
            return False, "Invalid width in settings.json"
        return True
    calls = fake_trials(core, monkeypatch, outcome)
    result = await core.fixing.fix_my_game(eid, mode="super_deep")
    assert result["status"] == "trying" and len(calls) >= 3
    assert core.library.get(eid).proton_version == "Proton - Experimental"
    assert "1280" in target.read_text()
    await core.fixing.undo_fix_my_game(eid, result["before"])
    assert target.read_bytes() == old and core.library.get(eid).proton_version == "Community Latest"


def test_loader_and_stack_evidence_guide_priorities():
    lookups = [dict(dll="app.dll", status="c000007b", event="lookup")]
    focus = "loader", "app.dll", ""
    ideas, _ = inv.experiments(focus, [], {}, lookups)
    assert "image format" in ideas[0]
    option = dict(label="Target", overrides=dict(executable="/game/one.exe"))
    assert inv.relevance(option, focus, {"lookup_history": [lookups]}) == -4
    render = dict(label="DXVK", overrides=dict(launch_args="-dx11"))
    assert inv.relevance(render, ("fault", "", ""), {"crash_clues": [dict(stack=["dxgi.dll"])]}) < 0


def test_multilevel_loader_refuses_linked_provider(tmp_path):
    root = tmp_path / "folder"
    root.mkdir()
    exe = root / "demo.exe"
    exe.write_bytes(build_pe([]))
    private = tmp_path / "outside"
    private.write_bytes(build_pe(["private.dll"]))
    (root / "widget_runtime.dll").symlink_to(private)
    row, = pc.load_report(SimpleNamespace(executable=str(exe), install_path=str(root)), tmp_path, [], ERROR)
    assert not row["game"] and not row["dependencies"]


async def test_unresolved_load_and_different_crash_are_both_retained(core, tmp_path, monkeypatch):
    """Regression for repeated identical dialogs mixed with a secondary failure."""
    from ezgd.library.super_deep import Session
    eid = setup(core, tmp_path, monkeypatch)
    monkeypatch.setattr(core.library, "steam_reference",
                        lambda *args: {"dlls64": ["widget_runtime.dll"], "prefix": "/private/never-open"})

    async def candidates(self, *args):
        self.initial = []
        return {str(i): dict(label="Setting " + str(i), overrides=dict(launch_args="-test" + str(i)))
                for i in range(14)}
    monkeypatch.setattr(Session, "candidates", candidates)
    monkeypatch.setattr(Session, "follow", no_suggestions)

    def simulated(_, ov, n):
        if ov.get("launch_args") == "-test2":
            return False, "Fatal error in renderer"
        return False, ERROR
    calls = fake_trials(core, monkeypatch, simulated)
    verdict = await core.fixing.fix_my_game(eid, mode="super_deep")
    analysis = verdict["analysis"]
    assert verdict["status"] == "not_fixed" and not verdict["applied"]
    assert "widget_runtime.dll" in verdict["reason"] and "different failure" in verdict["reason"]
    assert analysis["load_failures"][0]["steam_matches"] == ["widget_runtime.dll"]
    assert "/private/never-open" not in str(analysis)
    assert len(analysis["branches"]) == 1 and analysis["budget"] == 28
    assert analysis["reviews"] and all(ov["proton_version"] == "Proton - Experimental" for ov in calls)
    assert core.library.get(eid).proton_version == "Community Latest"
