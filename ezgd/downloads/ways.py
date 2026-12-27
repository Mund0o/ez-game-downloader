"""The ways to get a game: a page's links — sometimes hundreds of them — put together into what a person would choose
between, the best one first."""

from __future__ import annotations

from dataclasses import dataclass

from ezgd.catalog.models import DownloadMethod, MethodKind
from ezgd.installation.volumes import volume_info

# best first: everything in the app without another click, then what needs a click on a site
ORDER = ("parts", "torrent", "direct", "browser", "browser_parts")


@dataclass(frozen=True)
class Way:
    kind: str                       # one of ORDER
    name: str                       # "Pixeldrain", "Torrent"
    indices: tuple[int, ...]        # its links in the page's list, a set's parts in their order
    size: int | None = None         # None: the site does not say (of every part)
    extra: bool = False             # not the game itself: a repair, a patch

    @property
    def in_app(self) -> bool:
        """The app does it by itself, without a browser."""
        return self.kind in ("parts", "torrent", "direct")


def _host(m: DownloadMethod) -> str:
    return "Torrent" if m.kind == MethodKind.TORRENT else m.label.split("—")[0].strip()


def _file(m: DownloadMethod) -> str:
    return m.file_name or m.label.split("—")[-1].strip()


def _transfers(m: DownloadMethod) -> bool:
    return m.supported and m.kind in (MethodKind.TORRENT, MethodKind.DIRECT)


def ways(methods: list[DownloadMethod] | None) -> list[Way]:
    methods = methods or []
    sets: dict[tuple[str, str], list[tuple[int, int]]] = {}
    for i, m in enumerate(methods):
        v = volume_info(_file(m))
        if v is not None:
            sets.setdefault((_host(m), v.set_key), []).append((v.index, i))
    out, grouped = [], set()
    for (host, _key), parts in sets.items():
        idx = tuple(i for _, i in sorted(parts))
        if len(idx) < 2:
            continue
        # a set of which a part needs a browser cannot be had with one click: all of it is offered part by part
        kind = "parts" if all(_transfers(methods[i]) for i in idx) else "browser_parts"
        sizes = [methods[i].size_bytes for i in idx]
        out.append(Way(kind, host, idx, sum(sizes) if all(sizes) else None))
        grouped.update(idx)
    for i, m in enumerate(methods):
        if i in grouped:
            continue
        kind = "browser" if not _transfers(m) else "torrent" if m.kind == MethodKind.TORRENT else "direct"
        out.append(Way(kind, _host(m), (i,), m.size_bytes, "fix files only" in m.label.lower()))
    return sorted(out, key=lambda w: (w.extra, ORDER.index(w.kind), w.indices[0]))
