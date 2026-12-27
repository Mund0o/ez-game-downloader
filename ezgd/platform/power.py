"""Put the computer to sleep or shut it down (the user asked for it: "when all is done")."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess

from ezgd.platform import IS_WINDOWS
from ezgd.platform.hostenv import host_env

log = logging.getLogger(__name__)


def available() -> bool:
    return os.environ.get("EZGD_POWER", "1") != "0" and (IS_WINDOWS or shutil.which("systemctl") is not None)


def _run(cmd: list[str]) -> str | None:
    """None when it worked, else what went wrong."""
    if not available():
        return "this system offers no way to do it"
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, env=host_env(),
                           creationflags=subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    return None if r.returncode == 0 else (r.stderr or r.stdout).strip()[:200] or f"error {r.returncode}"


def sleep() -> str | None:
    log.info("putting the computer to sleep")
    return _run(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"] if IS_WINDOWS else ["systemctl", "suspend"])


def shut_down() -> str | None:
    log.info("shutting the computer down")
    return _run(["shutdown", "/s", "/t", "0"] if IS_WINDOWS else ["systemctl", "poweroff"])
