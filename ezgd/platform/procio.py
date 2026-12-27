"""How much another process (the unpacker) has read and written so far."""

from __future__ import annotations

import subprocess
import sys


def io_counts(proc: subprocess.Popen) -> tuple[int, int] | None:
    """(bytes read, bytes written) of a running process, or None where the system does not say."""
    if sys.platform == "win32":
        import ctypes

        class Counters(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in ("rops", "wops", "oops", "read", "written", "other")]
        c = Counters()
        k = ctypes.windll.kernel32
        k.GetProcessIoCounters.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        return (c.read, c.written) if k.GetProcessIoCounters(int(proc._handle), ctypes.byref(c)) else None
    try:
        with open(f"/proc/{proc.pid}/io", encoding="ascii") as fh:
            d = dict(line.split(": ") for line in fh.read().splitlines())
        return int(d["rchar"]), int(d["wchar"])
    except (OSError, ValueError, KeyError):
        return None
