"""The order downloads start in, as the user arranged it.

It is kept in each download's ``priority`` (higher first, then the older one), which is saved already: a database an
older version of the app can still open. Arranging numbers the whole list anew; a download added later has 0 and so
goes last."""

from __future__ import annotations

from typing import Iterable

from ezgd.downloads.models import DownloadTask


def in_order(tasks: Iterable[DownloadTask]) -> list[DownloadTask]:
    return sorted(tasks, key=lambda t: (-t.priority, t.id))


def move(tasks: Iterable[DownloadTask], task: DownloadTask, to: int) -> list[DownloadTask]:
    """``task`` to place ``to`` (0: first) among ``tasks``. Returns the downloads whose number changed."""
    order = in_order(tasks)
    order.remove(task)
    order.insert(max(0, min(to, len(order))), task)
    changed = []
    for n, t in zip(range(len(order), 0, -1), order):
        if t.priority != n:
            t.priority = n
            changed.append(t)
    return changed
