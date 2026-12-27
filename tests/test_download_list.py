"""Cancel all and Clear finished: what goes, what stays, and that nothing starts or turns off because of it."""

import asyncio
from types import SimpleNamespace

from PySide6.QtWidgets import QMessageBox

from ezgd.core.download_list import DownloadList
from ezgd.downloads.manager import DownloadCommandError
from ezgd.downloads.models import DownloadKind, DownloadStatus as D, DownloadTask
from standins import stand_in
from test_manager import build
from test_ui import ui                                           # noqa: F401


def make(m, tmp_path, *statuses):
    out = []
    for n, status in enumerate(statuses):
        t = DownloadTask(kind=DownloadKind.HTTP, title=f"G{n}", uri="https://x.test/f", dest_dir=str(tmp_path),
                         filename=f"g{n}.zip", status=status, total_bytes=100)
        m.repo.insert(t)
        m.tasks[t.id] = t
        (tmp_path / f"g{n}.zip").write_bytes(b"x")
        out.append(t)
    return out


def the_list(m, tmp_path, entries=(), refuse=lambda _i: None):
    async def choose(what):
        when.choice = what
    when = SimpleNamespace(choice="shutdown", choose=choose)
    return DownloadList(stand_in(tmp_path, downloads=m, when_done=when, _refuse_deleting_a_game=refuse,
                                 library=SimpleNamespace(all=lambda: list(entries)))), when


async def test_cancel_all_starts_nothing_and_leaves_the_computer_on(db, settings, local_client, tmp_path):
    m, _ = build(db, settings, local_client)
    tasks = make(m, tmp_path, D.DOWNLOADING, D.QUEUED, D.PAUSED, D.COMPLETED, D.FAILED)
    running = asyncio.create_task(asyncio.sleep(60))
    m._jobs[tasks[0].id] = running
    order, real = [], m.cancel

    async def cancel(i, delete):
        order.append((i, delete))
        return await real(i, delete)
    m.cancel = cancel

    def refuse(i):
        if i == tasks[2].id:
            raise DownloadCommandError("a game is in there")
    lst, when = the_list(m, tmp_path, refuse=refuse)
    assert await lst.cancel_all() == 3
    assert [t.status for t in tasks] == [D.CANCELLED] * 3 + [D.COMPLETED, D.FAILED]
    assert order == [(tasks[1].id, True), (tasks[2].id, False), (tasks[0].id, True)]      # the running one last
    assert running.cancelled() and when.choice == "nothing"
    assert await lst.cancel_all() == 0


async def test_clearing_keeps_files_failed_ones_and_what_is_being_unpacked(db, settings, local_client, tmp_path):
    m, _ = build(db, settings, local_client)
    done, cancelled, failed, paused, unpacking, adding = make(
        m, tmp_path, D.COMPLETED, D.CANCELLED, D.FAILED, D.PAUSED, D.COMPLETED, D.COMPLETED)
    m.finishing.add(adding.id)
    lst, _w = the_list(m, tmp_path, [SimpleNamespace(download_id=unpacking.id, status="extracting"),
                                     SimpleNamespace(download_id=done.id, status="installed")])
    assert await lst.clear_finished() == 2
    assert set(m.tasks) == {failed.id, paused.id, unpacking.id, adding.id} == {t.id for t in m.repo.all()}
    assert len(list(tmp_path.glob("g*.zip"))) == 6


def test_the_two_buttons(ui, qtbot, tmp_path, monkeypatch):  # noqa: F811
    win, core, _ = ui
    page = win.pages["downloads"]
    win.navigate("downloads")
    assert page.cancel_btn.isHidden() and page.clear_btn.isHidden()                 # nothing to do: not there
    for t in make(core.downloads, tmp_path, D.PAUSED, D.PAUSED, D.COMPLETED, D.FAILED):
        page.upsert(t.snapshot())
    assert not page.cancel_btn.isHidden() and not page.clear_btn.isHidden()
    asked = []
    answer = [QMessageBox.No]
    monkeypatch.setattr(QMessageBox, "question", lambda *a: (asked.append(a[2]), answer[0])[1])
    page.cancel_btn.click()
    assert "all 2 downloads" in asked[0] and page._on_the_way() == 2                # No: nothing happened
    answer[0] = QMessageBox.Yes
    page.cancel_btn.click()
    qtbot.waitUntil(lambda: page._on_the_way() == 0 and page.cancel_btn.isHidden(), timeout=5000)
    page.clear_btn.click()
    qtbot.waitUntil(lambda: [r.snap["status"] for r in page.rows.values()] == ["failed"], timeout=5000)
    assert page.clear_btn.isHidden() and len(asked) == 2


def test_browser_downloads_too():
    from ezgd.ui.dialogs.browser import BrowserDownloads, clearable
    assert clearable({"state": "completed", "library": "added"}) and clearable({"state": "cancelled", "library": ""})
    assert not clearable({"state": "completed", "library": "adding"})
    assert not clearable({"state": "interrupted", "library": ""})
    said = []
    items = {i: SimpleNamespace(id=i, final=f, queued=q) for i, f, q in ((1, None, False), (2, None, True), (3, {}, False))}
    BrowserDownloads.cancel_running(SimpleNamespace(items=items, cancel=said.append))
    assert said == [2, 1]
