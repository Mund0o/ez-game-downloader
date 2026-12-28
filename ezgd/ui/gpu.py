"""GPU acceleration (Settings → GPU acceleration): the parts that must be chosen before the QApplication exists.

Couch mode reads the setting itself each time it opens (see couch.make_couch). The in-app browser can only be
switched when the app starts, so this runs first and reads the setting straight from the
database (read-only: the core has not opened it yet).

If a start with GPU acceleration does not get as far as showing the window (a driver crash), the next start
leaves it out and says so — the switch can never lock anyone out of the app."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
from pathlib import Path

log = logging.getLogger(__name__)

# Windows / opt-in browser GPU flags (EZGD_BROWSER_GPU=1 on Linux).
CHROMIUM_FLAGS = ("--enable-features=VaapiVideoDecoder",)
# On Linux, Qt WebEngine 6.12 fails GBM on Wayland/hybrid laptops ("GBM is not supported with the current
# configuration. Fallback to Vulkan rendering in Chromium."), falls back to Vulkan while QQuickWidget runs OpenGL RHI
# on the main thread, and recreates MainWindow's native Wayland QWindow mid-exec() — crashing with SIGSEGV
# (EZGD-SEGV-F117EA). Software Qt Quick + Chromium CPU rasterization renders the download pop-up cleanly over wl_shm
# while leaving Couch Mode's hardware OpenGL window (CouchGLWindow) untouched.
LINUX_BROWSER_FLAGS = ("--disable-gpu", "--disable-gpu-compositing", "--disable-features=Vulkan")
MARKER = "gpu-start"                  # in the data folder while a GPU start is under way
BROWSER_MARKER = "gpu-browser"        # … from the first website drawn by the graphics card until the app has ended well
_browser_marker: Path | None = None   # where that goes, while websites are drawn by the graphics card


# Not ours: KDE's "Wallpaper Engine" plugin sets it inside the desktop shell, and every app started from the menu inherits
# it. It lets a page read other sites' data, and Cloudflare's "Verify you are human" check fails with it (AnkerGames).
UNSAFE_FLAG = "--disable-web-security"


def drop_unsafe_flag(env=os.environ) -> bool:
    """Before the web engine starts: the in-app browser keeps its site security whatever the environment says."""
    flags = env.get("QTWEBENGINE_CHROMIUM_FLAGS", "").split()
    kept = [f for f in flags if f.split("=", 1)[0] != UNSAFE_FLAG]
    if len(kept) == len(flags):
        return False
    if kept:
        env["QTWEBENGINE_CHROMIUM_FLAGS"] = " ".join(kept)
    else:
        del env["QTWEBENGINE_CHROMIUM_FLAGS"]
    log.info("in-app browser: ignored %s, set outside the app", UNSAFE_FLAG)
    return True


def configure_browser(env=os.environ, platform: str | None = None) -> None:
    """Configure Qt Quick / Qt WebEngine flags before QApplication starts so the Linux pop-up browser never hits the
    broken Wayland GBM → Vulkan → QQuickWidget RHI path."""
    plat = sys.platform if platform is None else platform
    if not plat.startswith("linux") or env.get("EZGD_BROWSER_GPU") == "1":
        return
    env.setdefault("QT_QUICK_BACKEND", "software")
    env.setdefault("QTWEBENGINE_FORCE_USE_GBM", "0")
    flags = [f for f in env.get("QTWEBENGINE_CHROMIUM_FLAGS", "").split()
             if not f.startswith("--enable-features=Vaapi")]
    for f in LINUX_BROWSER_FLAGS:
        if f not in flags:
            flags.append(f)
    env["QTWEBENGINE_CHROMIUM_FLAGS"] = " ".join(flags)


def start_browser(data: Path, database: Path, env=os.environ) -> str:
    """How websites are drawn on Linux, chosen before Qt starts: "off" (by the processor, the default), "on" (Settings →
    Use the graphics card for websites) or "skipped": the app did not end well the last time it did that, so it is
    left out this once."""
    global _browser_marker
    _browser_marker = None
    if not sys.platform.startswith("linux") or not stored_setting(database, "browser_gpu"):
        configure_browser(env)
        return "off"
    marker = data / BROWSER_MARKER
    if marker.exists():
        try:
            marker.unlink()
        except OSError:
            pass
        configure_browser(env)
        log.warning("in-app browser: the app did not end well with the graphics card; without it this time")
        return "skipped"
    # (what configure_browser set in the run this one was restarted from is inherited)
    flags = [f for f in env.get("QTWEBENGINE_CHROMIUM_FLAGS", "").split() if f not in LINUX_BROWSER_FLAGS]
    env.pop("QTWEBENGINE_CHROMIUM_FLAGS", None)
    if flags:
        env["QTWEBENGINE_CHROMIUM_FLAGS"] = " ".join(flags)
    for key, ours in (("QT_QUICK_BACKEND", "software"), ("QTWEBENGINE_FORCE_USE_GBM", "0")):
        if env.get(key) == ours:
            del env[key]
    _browser_marker = marker
    log.info("in-app browser: websites are drawn by the graphics card")
    return "on"


def browser_opened() -> None:
    """The first website of this run is about to be drawn."""
    if _browser_marker is not None:
        try:
            _browser_marker.write_text(str(os.getpid()))
        except OSError:
            pass


def browser_ended() -> None:
    """The browser is shut down and the app still runs: nothing went wrong."""
    if _browser_marker is not None:
        try:
            _browser_marker.unlink(missing_ok=True)
        except OSError:
            pass


def stored_setting(database: Path, key: str = "gpu_acceleration") -> bool:
    """A saved on/off value (False when unset or unreadable)."""
    if not database.exists():
        return False
    try:
        db = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=2)
        try:
            row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        finally:
            db.close()
        return bool(row) and json.loads(row[0]) is True
    except (sqlite3.Error, ValueError):
        return False


def apply_at_startup(data: Path, database: Path, env=os.environ) -> str:
    """Set Qt's and Chromium's GPU switches when the setting is on. Returns what happened: "off", "on", or
    "skipped" (the last GPU start did not finish)."""
    if not stored_setting(database):
        return "off"
    marker = data / MARKER
    if marker.exists():
        try:
            marker.unlink()
        except OSError:
            pass
        log.warning("GPU acceleration: the last start with it did not finish; starting without it this time")
        return "skipped"
    try:
        marker.write_text(str(os.getpid()))
    except OSError:
        pass
    # (Not QT_WIDGETS_RHI for every desktop window: those are painted by the CPU anyway, and composed through
    # OpenGL on Wayland a menu's first frame could show one item blown up across the whole menu until the mouse
    # moved. Couch mode's OpenGL window and the browser use the GPU without it.)
    if not sys.platform.startswith("linux") or env.get("EZGD_BROWSER_GPU") == "1":
        flags = env.get("QTWEBENGINE_CHROMIUM_FLAGS", "").split()
        env["QTWEBENGINE_CHROMIUM_FLAGS"] = " ".join(flags + [f for f in CHROMIUM_FLAGS if f not in flags])
        log.info("GPU acceleration on: couch mode and the in-app browser use the graphics card")
    else:
        configure_browser(env)
        log.info("GPU acceleration on: couch mode uses OpenGL")
    return "on"


def started(data: Path) -> None:
    """The window is up: the GPU start worked."""
    try:
        (data / MARKER).unlink(missing_ok=True)
    except OSError:
        pass
