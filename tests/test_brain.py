"""Offline checks for the optional Super Deep package. No real services or downloads."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import hashlib
import re
import sys
from types import SimpleNamespace

import httpx
import pytest

from ezgd.library import brain, brain_runtime, script_repair
from ezgd.sources.base import SourceError
from test_release_fixes import core, install  # noqa: F401
from test_ui import ui  # noqa: F401


def downloads(core, monkeypatch):
    monkeypatch.setattr(script_repair, "SUPER_DEEP_READY", True)
    files = {a.url: a.name.encode() for a in (brain.LINUX, brain.MINI, brain.QWEN)}
    core.brain.assets = tuple(replace(a, size=len(files[a.url]), sha=hashlib.sha256(files[a.url]).hexdigest())
                              for a in (brain.LINUX, brain.MINI, brain.QWEN))
    core.brain.total = sum(a.size for a in core.brain.assets)
    calls = []

    @asynccontextmanager
    async def stream(url, headers):
        data = files[url]
        offset = int(headers.get("Range", "bytes=0-")[6:-1])
        calls.append((url, offset))
        yield httpx.Response(206 if offset else 200, content=data[offset:],
                             headers={"Content-Range": f"bytes {offset}-{len(data)-1}/{len(data)}"})

    monkeypatch.setattr(core.client, "stream", stream)
    return calls, files


def assert_no_component_names(value):
    text = str(value).lower()
    assert not re.search(r"\bai\b|artificial intelligence", text)
    for part in ("minilm", "qwen", "model", "runtime", ".gguf", "llama.cpp"):
        assert part not in text


async def test_locked_fallback_and_missing_models(core, monkeypatch):
    monkeypatch.setattr(script_repair, "SUPER_DEEP_READY", False)
    assert not (await core.brain_control())["enabled"]
    with pytest.raises(SourceError, match="work in progress"):
        await core.brain_control("install")
    assert not core.brain.root.exists()
    calls, _ = downloads(core, monkeypatch)
    with pytest.raises(SourceError, match="Install what is needed"):
        await core.fixing.fix_my_game(123, mode="super_deep")
    with pytest.raises(SourceError):
        await core.set_setting("brain_enabled", True)
    assert not calls
    updates = []
    core.set_emitter(lambda name, value: updates.append(value) if name == "brain" else None)
    state = await core.brain_control("install")
    assert_no_component_names(updates)
    assert {s["activity"] for s in updates if s["installing"]} == {"Installing The Brain…"}
    assert state["enabled"] and state["installed"] and state["done"] == state["total"]
    assert len(calls) == 3
    await core.brain_control("off")
    assert core.brain.installed() and not core.settings.settings.brain_enabled
    assert await core.set_setting("brain_enabled", True)
    assert len(calls) == 3
    for asset in core.brain.assets:
        path = core.brain.package / asset.name
        path.unlink()
        with pytest.raises(SourceError, match="Install"):
            await core.fixing.fix_my_game(123, mode="super_deep")
        await core.brain_control("install")
    assert len(calls) == 6


async def test_resume_and_reject_bad_package(core, monkeypatch):
    calls, files = downloads(core, monkeypatch)
    folder = core.brain.package
    folder.mkdir(parents=True)
    (folder / "minilm.gguf.part").write_bytes(files[brain.MINI.url][:3])
    files[brain.QWEN.url] = b"!" * len(files[brain.QWEN.url])
    with pytest.raises(SourceError, match="failed verification") as error:
        await core.brain_control("install")
    assert_no_component_names(error.value)
    assert calls[1] == (brain.MINI.url, 3)
    assert not core.brain.installed() and not core.settings.settings.brain_enabled
    assert not (folder / "qwen3.gguf.part").exists()
    files[brain.QWEN.url] = brain.QWEN.name.encode()
    await core.brain_control("install")
    assert len(calls) == 4 and core.brain.installed()


@pytest.mark.parametrize("pause", ["off", "launch", "tests"])
async def test_interrupt_install(core, monkeypatch, pause):
    calls, _ = downloads(core, monkeypatch)
    started = asyncio.Event()

    @asynccontextmanager
    async def stall(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()
        yield

    monkeypatch.setattr(core.client, "stream", stall)
    job = asyncio.create_task(core.brain_control("install"))
    await asyncio.wait_for(started.wait(), 3)
    assert core.brain.status()["installing"]
    if pause == "off":
        await core.brain_control("off")
    elif pause == "launch":
        await asyncio.to_thread(core.library.before_play)
    else:
        async with core.fixing._testing(123):
            with pytest.raises(SourceError, match="game check"):
                await core.brain_control("install")
    result = await asyncio.wait_for(job, 3)
    assert "paused" in result["note"] and not result["enabled"]
    assert not calls and not core.brain.installed() and not core.brain.task
    assert not (core.brain.root / "busy").exists()


async def test_no_work_during_game_or_external_launch(core, monkeypatch):
    calls, _ = downloads(core, monkeypatch)
    monkeypatch.setattr(core.library, "running_ids", lambda: [123])
    with pytest.raises(SourceError, match="all games"):
        await core.brain_control("install")
    monkeypatch.setattr(core.library, "running_ids", lambda: [])
    core.brain.root.mkdir(parents=True)
    brain.external_play(core.paths.data)
    with pytest.raises(SourceError, match="all games"):
        await core.brain_control("install")
    assert not calls


def case(complex_case=False):
    session = SimpleNamespace(symptom="no_sound", base_ev={"text": "Audio device failed"},
                              blockers={"api"} if complex_case else set(), report={"notes": []},
                              layers=[], step=lambda *a: None)
    return session, [{"label": "Renderer"}, {"label": "Audio driver"}]


@pytest.mark.parametrize("hard,ambiguous,reply,first", [
    (False, False, None, "Audio driver"), (True, False, "B", "Audio driver"),
    (False, True, "B", "Audio driver"), (True, False, "X", "Renderer"),
    (True, False, "A; run a command", "Renderer"), (True, False, "C", "Renderer"),
])
async def test_models_only_reorder_known_tests(core, monkeypatch, hard, ambiguous, reply, first):
    downloads(core, monkeypatch)
    await core.brain_control("install")
    models = []

    async def request(package, archive, model, endpoint, body, *args):
        models.append(model)
        if model == brain.MINI:
            assert body["input"][1:] == ["Renderer", "Audio driver"]
            values = [[1, 0], [1, 0] if ambiguous else [0, 1], [1, 0]]
            return {"data": [dict(index=i, embedding=v + [0]*382) for i, v in enumerate(values)]}
        assert body["grammar"] == 'root ::= "A" | "B" | "X"'
        assert body["n_predict"] == 1 and endpoint == "/completion"
        if hard:
            assert "Missing functions api" in body["prompt"]
        return {"content": reply}

    monkeypatch.setattr(brain_runtime, "request", request)
    session, candidates = case(hard)
    messages = []
    session.step = lambda *args: messages.append(args)
    original = list(candidates)
    await core.brain.rank(session, candidates)
    assert_no_component_names([messages, session.report])
    assert models == ([brain.MINI, brain.QWEN] if hard or ambiguous else [brain.MINI])
    assert candidates[0]["label"] == first and all(c in original for c in candidates)
    assert not session.report["notes"]
    await core.brain_control("off")
    await core.brain.rank(session, original)
    assert len(models) <= 2 and original[0]["label"] == "Renderer"


@pytest.mark.parametrize("stop", ["off", "launch", "external"])
async def test_reap_real_worker_before_play_or_disable(core, monkeypatch, stop):
    downloads(core, monkeypatch)
    await core.brain_control("install")
    started = asyncio.Event()
    workers = []

    async def request(package, archive, model, endpoint, body, start, finish):
        proc = start([sys.executable, "-c", "import time; time.sleep(30)"])
        workers.append(proc)
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            finish(proc)

    monkeypatch.setattr(brain_runtime, "request", request)
    session, candidates = case(True)
    job = asyncio.create_task(core.brain.rank(session, candidates))
    await asyncio.wait_for(started.wait(), 3)
    if stop == "off":
        await core.brain_control("off")
    elif stop == "launch":
        await asyncio.to_thread(core.library.before_play)
    else:
        await asyncio.to_thread(brain.external_play, core.paths.data)
    assert workers[0].poll() is not None
    await asyncio.wait_for(job, 3)
    assert core.brain.proc is None and core.brain.task is None
    assert len(workers) == 1 and candidates[0]["label"] == "Renderer"
    assert core.brain.installed()


def test_desktop_install_and_switch(ui, qtbot, tmp_path, monkeypatch):
    from ezgd.ui.dialogs.diagnose import DiagnoseDialog
    win, core, _ = ui
    calls, _ = downloads(core, monkeypatch)
    e, _ = install(core, tmp_path, {})
    dlg = DiagnoseDialog(win.actions, e, win)
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.tabs.setCurrentIndex(1)
    panel = dlg.brain_panel
    qtbot.waitUntil(lambda: panel.control.isEnabled())
    assert panel.control.text() == "Install what is needed for The Brain"
    from PySide6.QtWidgets import QLabel
    assert_no_component_names([line.text() for line in dlg.super_page.findChildren(QLabel)])
    assert panel.status.text() == "Setup required" and not panel.run.isVisible()
    assert not panel.run.isEnabled() and not calls
    state = win.bridge.run_sync(core.brain_control())
    panel.show_status(dict(state, installing=True, activity="Installing MiniLM", done=state["total"] // 2))
    assert panel.progress.isVisible() and 45 <= panel.progress.value() <= 50
    assert panel.control.text() == "Pause installation" and "%" in panel.status.text()
    assert panel.info.text() == "Installing The Brain…"
    panel.show_status(state)
    panel.control.click()
    qtbot.waitUntil(lambda: panel.control.text() == "Turn off The Brain")
    assert panel.run.isEnabled() and len(calls) == 3
    panel.control.click()
    qtbot.waitUntil(lambda: panel.control.text() == "Turn on The Brain")
    assert panel.run.isEnabled() and not core.settings.settings.brain_enabled
    assert len(calls) == 3


def test_live_super_deep_page(ui, qtbot, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from ezgd.ui.dialogs.diagnose import DiagnoseDialog

    win, core, _ = ui
    downloads(core, monkeypatch)
    win.bridge.run_sync(core.brain_control("install"))
    e, _ = install(core, tmp_path, {})
    dlg = DiagnoseDialog(win.actions, e, win)
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.tabs.setCurrentIndex(1)
    page, panel = dlg.super_page, dlg.brain_panel
    qtbot.waitUntil(lambda: panel.run.isVisible() and bool(dlg.verdict_text))

    async def check(entry_id, symptom, mode):
        assert mode == "super_deep"
        core.emit("fixmygame", dict(id=entry_id, step="Testing", status="running", detail="Audio", progress=.55))
        await asyncio.wait_for(stop.wait(), 5)
        return dict(status="cancelled", applied=[], analysis={"tests": 2, "brain": [{"models": ["MiniLM"]}]})

    stop = asyncio.Event()

    async def cancel():
        stop.set()

    monkeypatch.setattr(core.fixing, "fix_my_game", check)
    monkeypatch.setattr(core.fixing, "cancel_trials", cancel)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.Yes)
    dlg.symptom.setCurrentIndex(dlg.symptom.findData("no_sound"))
    qtbot.waitUntil(lambda: not dlg.busy.isVisibleTo(dlg.tabs.widget(0)))
    assert page.hint.text() == "No sound"
    panel.run.click()
    qtbot.waitUntil(lambda: page.progress.value() == 55)
    assert page.isVisible() and page.stop.isVisible() and not panel.run.isEnabled()
    assert page.badge.text() == "Testing" and page.detail.text() == "Audio"
    panel.control.click()
    qtbot.waitUntil(lambda: panel.status.text() == "Off")
    assert not stop.is_set()
    page.stop.click()
    qtbot.waitUntil(lambda: dlg.tabs.currentIndex() == 0)
    assert panel.run.isEnabled() and page.badge.text() == "Stopped"
    assert "2 tests" in page.hint.text() and "The Brain" in page.hint.text()
    assert_no_component_names(page.hint.text())
    assert page.stop.isHidden() and page.progress.isHidden()


def test_controller_setup(ui, qtbot, monkeypatch):
    from test_couch_ui import _open_couch
    win, core, _ = ui
    calls, _ = downloads(core, monkeypatch)
    couch = _open_couch(win, qtbot)
    couch._repair_mode(SimpleNamespace(id=101, title="Example"), "no_start")
    couch.overlay.focus = 3
    couch._overlay_command("a")
    qtbot.waitUntil(lambda: couch.overlay.buttons[0][0] == "Install what is needed for The Brain")
    assert not calls
    assert_no_component_names([couch.overlay.text, couch.overlay.lines])
    # Older status payloads may contain a component name. Never render it.
    couch.overlay.tag = "brain"
    couch.brain_progress(dict(installing=True, activity="Installing runtime", done=1, total=2))
    assert "50%" in couch.overlay.text
    assert_no_component_names(couch.overlay.text)
    couch._overlay_command("a")
    qtbot.waitUntil(lambda: couch.overlay.buttons[0][0] == "Run Super Deep")
    assert len(calls) == 3
    couch._overlay_command("a")
    assert "backs up scripts" in couch.overlay.text
    couch._overlay_command("b")
    qtbot.waitUntil(lambda: couch.overlay.buttons[0][0] == "Run Super Deep")
    couch._overlay_command("down")
    couch._overlay_command("a")
    qtbot.waitUntil(lambda: not core.settings.settings.brain_enabled and couch.overlay.title == "Super Deep")
    couch._overlay_command("b")
    assert couch.overlay.title == "Diagnosis depth" and couch.overlay.buttons[couch.overlay.focus][0] == "Super Deep"
    couch.force_close()
    qtbot.waitUntil(win.isVisible)


async def test_super_deep_runs_ranked_test_and_stops_worker_first(core, tmp_path, monkeypatch):
    from test_super_deep import fake_trials

    downloads(core, monkeypatch)
    await core.brain_control("install")
    e, _ = install(core, tmp_path, {})
    seen = []

    def trial(folder, settings, number):
        assert core.brain.task is None and not core.brain.proc
        return (settings.get("launch_args") == "-good", "Audio device failed")

    calls = fake_trials(core, monkeypatch, trial)
    monkeypatch.setattr(core.library, "trial_candidates", lambda *a, **k: [
        dict(label=name, gen_id="test", overrides={"launch_args": arg})
        for name, arg in [("Renderer", "-bad"), ("Audio driver", "-good")]])

    async def request(package, archive, model, endpoint, body, start, finish):
        seen.append(model)
        if model == brain.QWEN:
            return {"content": "A"}
        return {"data": [dict(index=i, embedding=([1, 0] if i == 0 or text == "Audio driver"
                                                  else [0, 1]) + [0]*382)
                         for i, text in enumerate(body["input"])]}

    monkeypatch.setattr(brain_runtime, "request", request)
    outcome = await core.fixing.fix_my_game(e.id, symptom="no_sound", mode="super_deep")
    assert seen and seen[0] == brain.MINI
    assert outcome["analysis"]["brain"][0]["selected"]
    assert_no_component_names([outcome["steps"], outcome["analysis"]["brain"], outcome["share"]])
    assert calls[1]["launch_args"] == "-good"


async def test_bad_worker_output_and_timeout_keep_existing_order(core, monkeypatch):
    downloads(core, monkeypatch)
    await core.brain_control("install")
    session, candidates = case()

    async def broken(*args):
        return {"data": [{"index": 0, "embedding": [float("nan")]*384}]}

    monkeypatch.setattr(brain_runtime, "request", broken)
    await core.brain.rank(session, candidates)
    assert session.report["notes"] and candidates[0]["label"] == "Renderer"

    async def stall(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(brain_runtime, "request", stall)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(.1):
            await core.brain.rank(session, candidates)
    assert core.brain.task is None and not (core.brain.root / "busy").exists()
    assert candidates[0]["label"] == "Renderer"


@pytest.mark.parametrize("phase", ["setup", "startup"])
async def test_brain_files_must_remain_verified_as_a_set(core, monkeypatch, phase):
    downloads(core, monkeypatch)
    worker = core.brain
    first, _, last = worker.assets
    confirmed = worker.package / first.name
    def change_earlier_file():
        confirmed.write_bytes(b"?" * first.size)
    if phase == "setup":
        fetch = worker._fetch
        async def changing_fetch(asset, completed):
            await fetch(asset, completed)
            if asset == last:
                change_earlier_file()
        monkeypatch.setattr(worker, "_fetch", changing_fetch)
        with pytest.raises(SourceError):
            await core.brain_control("install")
    else:
        await core.brain_control("install")
        worker.verified = None
        digest = worker._digest
        async def changing_digest(path, sha):
            result = await digest(path, sha)
            if path.name == last.name:
                change_earlier_file()
            return result
        async def forbidden(*args, **kwargs):
            pytest.fail("The worker must not start with changed files")
        monkeypatch.setattr(worker, "_digest", changing_digest)
        monkeypatch.setattr(brain_runtime, "request", forbidden)
        with pytest.raises(SourceError):
            await worker._ask(last, "/completion", {})
    assert not worker.installed()


async def test_text_false_turns_brain_off(core, monkeypatch):
    downloads(core, monkeypatch)
    await core.brain_control("install")
    assert not await core.set_setting("brain_enabled", "false")
    assert not core.settings.settings.brain_enabled


async def test_brain_rejects_linked_manifest(core, monkeypatch):
    downloads(core, monkeypatch)
    await core.brain_control("install")
    ready = core.brain.package / "ready.json"
    target = ready.rename(ready.with_name("copy.json"))
    ready.symlink_to(target)
    assert not core.brain.installed()
