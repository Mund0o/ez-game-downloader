"""Multi-part archives: recognise the parts of a set and decide when the set is complete.

Sites split big games into ``Game.part1.rar … Game.part7.rar`` (also ``part01``), ``Game.7z.001 …``, ``Game.zip.001``,
``Game.001``, the old RAR style ``Game.rar`` + ``Game.r00, .r01 …`` or a spanned zip ``Game.z01 … Game.zip``. Each part
is downloaded separately, so extraction must wait until every part is present; extracting starts from the first volume.

The archives say themselves whether another part follows (RAR's end block, 7z's and zip's sizes): that is believed over
the number of links on a page and over the parts' sizes, which are only used when the files do not tell.
"""

from __future__ import annotations

import re
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path

_PART_RAR = re.compile(r"^(?P<base>.+?)[ ._-]+part(?P<n>\d{1,4})\.rar$", re.I)
_SPLIT = re.compile(r"^(?P<base>.+?)(?P<ext>\.(?:7z|zip|rar|tar))?\.(?P<n>\d{3})$", re.I)
_OLD_RAR = re.compile(r"^(?P<base>.+)\.(?:rar|r(?P<n>\d{2,3}))$", re.I)
_SPAN_ZIP = re.compile(r"^(?P<base>.+)\.z(?P<n>\d{2,3})$", re.I)
# "Game.part2 (1).rar", "Game.7z (1).002": the browser's and the app's name for a file whose name was taken
_COPY = re.compile(r"^(.+[ ._-]part\d{1,4}|.+\.(?:7z|zip|rar|tar)) ?\(\d{1,2}\)(\.(?:rar|\d{3}))$", re.I)


@dataclass(frozen=True)
class Volume:
    set_key: str          # identifies the set (lower-case base name + style)
    index: int            # 1-based position in the set
    first_name: str       # file name of the first volume (where extraction starts)


def volume_info(name: str) -> Volume | None:
    """Volume details for a file name, or None if it is not part of a multi-part set."""
    name = Path(name).name
    m = _PART_RAR.match(name)
    if m:
        width = len(m.group("n"))
        return Volume(f"{m.group('base').lower()}|partrar", int(m.group("n")),
                      f"{name[:m.start('n')]}{1:0{width}d}{name[m.end('n'):]}")
    m = _SPLIT.match(name)
    if m:
        ext = m.group("ext") or ""
        return Volume(f"{m.group('base').lower()}{ext.lower()}|split", int(m.group("n")),
                      f"{m.group('base')}{ext}.001")
    m = _SPAN_ZIP.match(name)
    if m:                                     # opened from the .zip (which holds the end): counted as the 1st
        return Volume(f"{m.group('base').lower()}|spanzip", int(m.group("n")) + 1, f"{m.group('base')}.zip")
    m = _OLD_RAR.match(name)
    if m and m.group("n") is not None:        # .r00 is the 2nd volume, the .rar itself is the 1st
        return Volume(f"{m.group('base').lower()}|oldrar", int(m.group("n")) + 2, f"{m.group('base')}.rar")
    return None


def old_rar_head(name: str, siblings: list[str]) -> Volume | None:
    """``Game.rar`` is the first volume of an old-style set only when ``Game.r00`` exists next to it."""
    m = _OLD_RAR.match(Path(name).name)
    if not m or m.group("n") is not None:
        return None
    base = m.group("base").lower()
    if any(re.fullmatch(re.escape(base) + r"\.r\d{2,3}", s, re.I) for s in siblings):
        return Volume(f"{base}|oldrar", 1, Path(name).name)
    return None


def plain_part_name(name: str) -> str:
    """``Game.part2 (1).rar`` → ``Game.part2.rar`` (an extractor finds the parts by their names); others unchanged."""
    m = _COPY.match(name)
    return m.group(1) + m.group(2) if m else name


def volume_of(path: Path) -> Volume | None:
    """Volume details for a file, also for a set's ``Game.rar`` / ``Game.zip``, whose name does not tell: from its own
    header, or from the parts next to it. None for a whole archive that is only named like a part
    (``The.Last.of.Us.Part2.rar``)."""
    v = volume_info(path.name)
    if v is not None and v.set_key.endswith("|partrar") and _is_rar_volume(path) is False:
        return None
    ext = path.suffix.lower()
    if v is not None or ext not in (".rar", ".zip"):
        return v
    base = path.name[:-4].lower()
    if ext == ".rar" and _is_rar_volume(path):
        return Volume(f"{base}|oldrar", 1, path.name)
    if ext == ".zip" and (_zip_disks(path) or 1) > 1:
        return Volume(f"{base}|spanzip", 1, path.name)
    try:
        names = [p.name for p in path.parent.iterdir()]
    except OSError:
        return None
    if ext == ".rar":
        return old_rar_head(path.name, names)
    if _zip_disks(path) is None and any(n.lower() == f"{base}.z01" for n in names):
        return Volume(f"{base}|spanzip", 1, path.name)
    return None


# ----------------------------------------------------------- what the files say
def _tail(path: Path, n: int) -> bytes:
    with open(path, "rb") as fh:
        fh.seek(0, 2)
        fh.seek(max(0, fh.tell() - n))
        return fh.read(n)


def _vint(data: bytes, at: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        b = data[at]
        at += 1
        value |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return value, at


def _is_rar_volume(path: Path) -> bool | None:
    """Does the archive's own header say it is one volume of a set? None: it does not tell (encrypted, not a RAR)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(64)
        if head.startswith(b"Rar!\x1a\x07\x01\x00"):
            _size, at = _vint(head, 12)
            kind, at = _vint(head, at)
            flags, at = _vint(head, at)
            if kind != 1:                         # (its headers are encrypted)
                return None
            if flags & 1:
                _extra, at = _vint(head, at)
            return bool(_vint(head, at)[0] & 1)
        if head.startswith(b"Rar!\x1a\x07\x00") and head[9] == 0x73:
            return bool(struct.unpack_from("<H", head, 10)[0] & 1)
    except (OSError, IndexError, struct.error):
        pass
    return None


def _rar_is_last(path: Path) -> bool | None:
    """RAR's end block: does another volume follow? None: it has none, or it is encrypted."""
    try:
        tail = _tail(path, 32)
    except OSError:
        return None
    if len(tail) >= 8 and tail[-4:-1] == b"\x03\x05\x04" and tail[-1] in (0, 1) and \
            zlib.crc32(tail[-4:]) == struct.unpack("<I", tail[-8:-4])[0]:
        return tail[-1] == 0                      # RAR 5
    for size in range(7, min(len(tail), 24) + 1):          # RAR 4: optional fields make it 7–20 bytes long
        block = tail[-size:]
        crc, kind, flags, length = struct.unpack_from("<HBHH", block)
        if kind == 0x7B and length == size and zlib.crc32(block[2:]) & 0xFFFF == crc:
            return not flags & 1
    return None


def _zip_disks(path: Path) -> int | None:
    """Number of files a zip was split into, from its end record (1: not split). None: no end record here."""
    try:
        tail = _tail(path, 22 + 4096)             # (a comment may follow the record)
    except OSError:
        return None
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or len(tail) - at < 22:
        return None
    disk = struct.unpack_from("<H", tail, at + 4)[0]
    return disk + 1 if disk != 0xFFFF else None


def _all_there(set_key: str, parts: dict[int, Path]) -> bool | None:
    """Do these parts (1 … n without a gap) make the whole archive? None: the files do not tell."""
    first, last = parts[1], parts[max(parts)]
    try:
        if set_key.endswith(("|partrar", "|oldrar")):
            return _rar_is_last(last)
        if set_key.endswith("|spanzip"):
            disks = _zip_disks(first)
            return None if disks is None else len(parts) >= disks
        with open(first, "rb") as fh:
            head = fh.read(32)
        if head.startswith(b"7z\xbc\xaf\x27\x1c") and len(head) == 32:
            offset, size = struct.unpack_from("<QQ", head, 12)
            return sum(p.stat().st_size for p in parts.values()) >= 32 + offset + size
        if head.startswith(b"Rar!"):
            return _rar_is_last(last)
        if head.startswith(b"PK") and b"PK\x05\x06" in _tail(last, 22):
            return True
    except (OSError, struct.error):
        pass
    return None


@dataclass
class SetStatus:
    set_key: str
    first: Path | None        # first volume, if present
    have: list[int]
    expected: int | None      # from the game page, when it lists the parts
    complete: bool
    missing: list[int]
    arriving: list[int] = field(default_factory=list)      # still downloading, or waiting to
    more: bool = False        # the last part here says that another one follows

    @property
    def unusable(self) -> bool:
        """Certainly not whole: extracting it can only fail."""
        top = max(self.have) if self.have else 0
        return not self.have or self.more or bool(self.arriving) or any(i < top for i in self.missing)

    @property
    def summary(self) -> str:
        total = self.expected or (max(self.have) if self.have else 0)
        if self.complete:
            return f"all {len(self.have)} parts downloaded"
        if self.expected:
            return f"{len(self.have)} of {self.expected} parts downloaded"
        return f"{len(self.have)} part(s) downloaded" + (f" (missing part {', '.join(map(str, self.missing))})"
                                                       if self.missing else f", waiting for more after part {total}")


def set_status(folder: Path, set_key: str, expected: int | None = None, arriving: list[str] = ()) -> SetStatus:
    """Which parts of ``set_key`` are present in ``folder`` (finished files only; ``.part`` downloads are
    still in progress) and whether the set is complete. ``arriving``: names of files still being downloaded or waiting
    to be — a set is never complete while one of its own is among them.

    The archive's own word on where it ends comes first. Without it: every part the page lists, and without a known
    count the parts are contiguous from 1 and the last one is smaller than the first (volumes are fixed-size except
    the last).
    """
    parts: dict[int, Path] = {}
    try:
        files = [p for p in folder.iterdir() if p.is_file()]
    except OSError:
        files = []
    head = {"oldrar": ".rar", "spanzip": ".zip"}.get(set_key.rpartition("|")[2])
    for p in files:
        v = volume_info(p.name)
        if v is not None and v.set_key == set_key:
            parts[v.index] = p
        elif head and p.name.lower() == set_key.rpartition("|")[0] + head:
            parts[1] = p
    coming = set()
    for n in arriving:
        n = plain_part_name(Path(n).name)
        v = volume_info(n)
        if v is not None and v.set_key == set_key:
            coming.add(v.index)
        elif head and n.lower() == set_key.rpartition("|")[0] + head:
            coming.add(1)
    have = sorted(parts)
    top = max(have, default=0)
    gap = any(i not in parts for i in range(1, top + 1))
    ends = _all_there(set_key, parts) if have and not gap else None
    if ends:
        expected = top                             # (a page may list the links of another release)
    elif ends is False and expected is not None and expected <= top:
        expected = None
    if expected is not None and coming:
        expected = max(expected, *coming)
    missing = [i for i in range(1, max(top, expected or 0, *coming, 0) + 1) if i not in parts]
    if ends is not None:
        whole = ends
    elif expected:
        whole = True
    else:
        try:
            whole = top > 1 and not gap and parts[top].stat().st_size < parts[1].stat().st_size
        except OSError:
            whole = False
    return SetStatus(set_key, parts.get(1), have, expected, bool(have) and whole and not missing and not coming,
                     missing, sorted(coming), ends is False)


def expected_parts(file_names: list[str], set_key: str) -> int | None:
    """Number of parts a game page lists for ``set_key`` (from its download links' file names)."""
    idx = {v.index for v in (volume_info(n) for n in file_names if n) if v is not None and v.set_key == set_key}
    if not idx:
        return None
    return max(idx)
