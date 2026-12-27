"""Library operations: registration, executables, launching, duplicates, removal."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ezgd.core.fsutil import is_within, safe_dirname
from ezgd.database.repositories import GameRepository, LibraryRepository
from ezgd.library import advisor, controller_log, crashes, errorbox, fixes, fixgen, picture, probes, repack, saves, screenread, steamrun
from ezgd.library.executables import Candidate, find_executables, rank
from ezgd.library.models import CompatConfig, LaunchMethod, LibraryEntry, LibraryStatus
from ezgd.platform import IS_LINUX, IS_WINDOWS
from ezgd.platform import hidden as hidden_mod
from ezgd.platform import repaint
from ezgd.platform import launcher, steam, steaminput
from ezgd.platform.paths import AppPaths
from ezgd.platform.proton import (OPTIONS_BY_KEY, prefix_ready, suggest_dll_overrides, validate_overrides,
                                  winetricks_command, winetricks_env)

log = logging.getLogger(__name__)


class LibraryError(Exception):
    pass


def _prefix_processes(prefix: Path) -> list[int]:
    """PIDs of processes (wineserver, Wine programs) working on ``prefix`` — from their environment (Linux)."""
    marks = (f"STEAM_COMPAT_DATA_PATH={prefix}".encode(), f"WINEPREFIX={prefix}/pfx".encode(),
             f"WINEPREFIX={prefix}".encode())
    pids = []
    for d in Path("/proc").iterdir() if Path("/proc").is_dir() else []:
        if not d.name.isdigit() or int(d.name) == os.getpid():
            continue
        try:
            env = (d / "environ").read_bytes()
        except OSError:
            continue
        if any(m + b"\0" in env or env.endswith(m) for m in marks):
            pids.append(int(d.name))
    return pids


def _trial_children(proc, prefix, root, proc_root=Path("/proc")):
    """After a launcher exits, only follow identified game binaries in this private trial."""
    found = {}
    owned = set(_prefix_processes(prefix))
    if not IS_LINUX:
        return found
    for item in proc_root.iterdir():
        if not item.name.isdigit() or int(item.name) == proc.pid:
            continue
        try:
            pid = int(item.name)
            stat = (item / "stat").read_text().rsplit(")", 1)[1].split()
            if stat[0] == "Z" or (pid not in owned and int(stat[3]) != proc.pid):
                continue
            argv = (item / "cmdline").read_bytes()[:8192].split(b"\0")
            for arg in argv[:3]:
                path = Path(os.fsdecode(arg).replace("\\", "/").removeprefix("Z:"))
                if not path.is_absolute() and path.suffix.lower() == ".exe":
                    path = (item / "cwd").resolve() / path
                if path.is_absolute() and path.resolve().is_relative_to(root) and path.is_file():
                    found[pid] = path.name
                    break
        except (OSError, IndexError, ValueError, RuntimeError):
            continue
    return found


def _proc_state(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return ""


def _proc_name(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return str(pid)


def _stop_prefix_processes(prefix: Path, wait: float = 10.0) -> None:
    """Let a throw-away prefix's wineserver finish (it exits a few seconds after the game), then stop leftovers."""
    import signal
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline and _prefix_processes(prefix):
        time.sleep(0.5)
    for pid in _prefix_processes(prefix):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    time.sleep(0.5)


def _split_options(opts: str) -> tuple[list[str], list[str]]:
    """Steam launch options → (tokens before %command%, game arguments after it)."""
    import shlex as _shlex
    tokens = _shlex.split(opts or "")
    if "%command%" in tokens:
        i = tokens.index("%command%")
        return tokens[:i], tokens[i + 1:]
    return [], tokens


def merge_overrides(a: dict, b: dict) -> dict | None:
    """Two tested setups as one; None when they contradict each other."""
    import shlex as _shlex
    out: dict = {}
    if a.get("executable") and b.get("executable") and a["executable"] != b["executable"]:
        return None
    if a.get("executable") or b.get("executable"):
        out["executable"] = a.get("executable") or b["executable"]
    pa, pb = a.get("proton_version"), b.get("proton_version")
    if pa and pb and pa != pb:
        return None
    if pa or pb:
        out["proton_version"] = pa or pb
    la, lb = a.get("launch_args"), b.get("launch_args")
    if la and lb:
        try:
            (bef_a, aft_a), (bef_b, aft_b) = _split_options(la), _split_options(lb)
        except ValueError:
            return None
        keys = {t.split("=", 1)[0] for t in bef_a if "=" in t}
        if any("=" in t and t.split("=", 1)[0] in keys and t not in bef_a for t in bef_b):
            return None                                  # same variable, different value
        before = bef_a + [t for t in bef_b if t not in bef_a]
        after = aft_a + [t for t in aft_b if t not in aft_a]
        args = {t.lower() for t in after}
        if (sum(t.startswith(("-force-d3d", "-force-vulkan", "-force-gl"))
                for t in args) > 1 or ("--rendering-driver" in args and {"vulkan", "opengl3"} <= args)):
            return None
        if ((args & {"-dx11", "-d3d11"} and args & {"-dx12", "-d3d12", "-vulkan"})
                or (args & {"-dx12", "-d3d12"} and "-vulkan" in args)
                or {"-windowed", "-fullscreen"} <= args):
            return None
        out["launch_args"] = " ".join([_shlex.quote(t) if "=" not in t else
                                       t.split("=", 1)[0] + "=" + _shlex.quote(t.split("=", 1)[1]) for t in before]
                                      + ["%command%"] + [_shlex.quote(t) for t in after])
    elif la or lb:
        out["launch_args"] = la or lb
    ca, cb = a.get("compat"), b.get("compat")
    if ca and cb:
        c = dict(ca)
        c["options"] = sorted(set(ca.get("options") or []) | set(cb.get("options") or []))
        c["fixes"] = sorted(set(ca.get("fixes") or []) | set(cb.get("fixes") or []))
        dlls: dict[str, str] = {}
        for part in ";".join(x for x in (ca.get("dll_overrides"), cb.get("dll_overrides")) if x).split(";"):
            if "=" not in part:
                continue
            name, mode = part.split("=", 1)
            if name.lower() in dlls and dlls[name.lower()] != mode:
                return None
            dlls[name.lower()] = mode
        c["dll_overrides"] = ";".join(f"{k}={v}" for k, v in dlls.items())
        out["compat"] = c
    elif ca or cb:
        out["compat"] = ca or cb
    edits = (a.get("edits") or []) + (b.get("edits") or [])
    if edits:
        values = {}
        if any(e.get("kind") == "clean_ini" for e in edits) and len(edits) > 1:
            return None
        for edit in edits:
            key = (edit.get("path"), edit.get("section"), edit.get("key"))
            if key in values and values[key] != edit.get("value"):
                return None
            values[key] = edit.get("value")
        out["edits"] = edits
    wa, wb = a.get("winetricks") or [], b.get("winetricks") or []
    if any(v.startswith("win") and v[3:].isdigit() or v in ("winxp", "vista") for v in wa) and \
            any(v.startswith("win") and v[3:].isdigit() or v in ("winxp", "vista") for v in wb):
        return None                                        # two different Windows versions
    if wa or wb:
        out["winetricks"] = wa + [v for v in wb if v not in wa]
    ra, rb = a.get("registry") or [], b.get("registry") or []
    if ra or rb:
        out["registry"] = ra + [f for f in rb if f not in ra]
    return out


def _drew_frames(text: str) -> bool | None:
    """Did the game start presenting frames? (DXVK / vkd3d-proton log their swap chain.) None = cannot tell."""
    import re as _re
    if _re.search(r"(Presenter: Actual swap ?chain properties|DxvkPresenter|vkd3d.*[Ss]wapchain|"
                  r"Creating swap ?chain|swapchain.*created|D3D11SwapChain|DXGI: .*Swapchain)", text):
        return True
    if _re.search(r"DXVK: v\d", text) and not _re.search(r'Loaded L"[^"]*[\\/]d3d12(core)?\.dll"', text, _re.I):
        return False                                # DXVK started, but no swap chain was ever made
    return None         # OpenGL / native Vulkan / WineD3D / D3D12 (vkd3d-proton's swap chain logs nothing): unknown


def _with_meter(fv: dict, shown: str, shown_why: str, frames: bool | None,
                answers: bool = False) -> tuple[str, str, bool | None]:
    """The picture's verdict and "drew frames", corrected by the frame meter (probes.frame_verdict): frames counted
    beat a black screenshot (Wildlands' hidden window was always captured black while it drew); frames that stopped
    while it still ran are a freeze; no frames at all from a Vulkan game is a black screen. ``answers``: it draws when
    asked (repaint.QuietWatch) — a quiet menu whose picture does not change ("IT THINKS!") is not frozen."""
    if fv["drawing"] is True:
        if fv["stalled"] and shown in ("unknown", "black"):
            return "frozen", fv["text"], True
        if not fv["stalled"] and shown == "black":
            return "unknown", "its window was captured black, but " + fv["text"], True
        if not fv["stalled"] and shown == "frozen" and answers:
            return "unknown", "its picture did not change, but it draws when asked", True
        return shown, shown_why, True
    if fv["drawing"] is False and frames is not True:
        return shown, shown_why, False
    return shown, shown_why, frames


def _trial_reason(text: str) -> str:
    """Short reason for a failed trial run, from its Wine log."""
    import re as _re
    msgs = errorbox.messages(text)
    if msgs:                                           # the game said it itself
        return f"the game showed an error: “{msgs[-1][:200]}”"
    seen = [ln for ln in screenread.from_log(text) if screenread.STRONG.search(ln)]
    if seen:                                           # … or drew it on its screen
        return f"the game's screen showed: “{seen[0][:200]}”"
    m = _re.search(r"Library ([\w.\-]+\.dll) \(which is needed by", text, _re.I)
    if m:
        return f"{m.group(1)} not found"
    m = _re.search(r"unimplemented function ([\w.\-]+\.dll\.\S+)", text, _re.I)
    if m:
        return f"unimplemented function {m.group(1)}"
    m = _re.search(r"Unhandled exception code ([0-9a-f]{8}).*addr 0x([0-9a-f]+)", text, _re.I)
    if m:
        return {"c0000005": "access violation", "c000001d": "illegal CPU instruction"}.get(m.group(1).lower(),
                                                                                           f"exception {m.group(1)}")
    m = _re.search(r"(EasyAntiCheat|BattlEye)", text)
    if m:
        return f"{m.group(1)} anti-cheat"
    return ""


class _BoxWatch:
    """Follows a game's log while it runs: has it opened an error pop-up (see ezgd.library.errorbox)?"""

    def __init__(self, log_path: Path, offset: int):
        self.path, self.pos, self.tail, self.found = log_path, offset, "", False
        self.notice = False                         # a harmless notice (errorbox.is_notice) is waiting for OK

    def seen(self) -> bool:
        if self.found or self.notice:
            return True
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self.pos)
                chunk = fh.read(4 * 1024 * 1024).decode("utf-8", "replace")
                self.pos = fh.tell()
        except OSError:
            return False
        text = self.tail + chunk
        self.tail = text[-400:]
        if errorbox.shown(text):
            self.found = True
            self.text = text
        elif errorbox.notice_shown(text):
            self.notice = True
            self.tail = ""                              # (read once, not again from the overlap)
        return self.found or self.notice

    def messages(self) -> list[str]:
        return errorbox.messages(getattr(self, "text", ""))


_DEEP_KEEP = re.compile(r":trace:(reg:(NtOpenKeyEx|NtCreateKey)|file:NtCreateFile)\b")
_RELAY_NOISE = re.compile(r"^[0-9a-f]+:(Call|Ret) +(PE DLL|LDR notification|driver |TLS callback|window proc|"
                          r"winevent hook|message callback|hook proc|timer proc|callback|thread proc)|:trace:relay:")
_OPEN_EXISTING = re.compile(r'^([0-9a-f]+):trace:file:NtCreateFile handle=\S+ access=\S+ name=L"\\\\\?\?\\\\([^"]+)"'
                            r'[^\n]*? disp=1 ')


_ESSENTIAL = re.compile(r":trace:loaddll:|:ezgd:|:trace:msgbox:|:err:|Unhandled exception|not found|"
                        r"virtual_unwind backtrace|dispatch_exception code=c")


def _essentials(middle: str, limit: int = 512 * 1024) -> str:
    """What the investigator needs from the middle of a long run (which DLLs loaded and from where, what was
    missing, error boxes, crashes) — a working run's DLL list was cut out with the rest of the middle."""
    out, size = [], 0
    for ln in middle.splitlines(True):
        if _ESSENTIAL.search(ln):
            out.append(ln)
            size += len(ln)
            if size > limit:
                break
    return "".join(out)


def _read_run(path: Path, offset: int, condense: bool = False, head: int = 2 << 20, tail: int = 6 << 20) -> str:
    """One run's part of a log. Long logs: the start (what loaded) and the end (how it ended) — the crash is at
    the end, and reading only the first 8 MB lost it. ``condense``: a "look closer" run, registry lines other than
    key lookups dropped (they are most of it)."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            fh.seek(offset)
            if condense:
                keep = []
                for raw in fh:
                    ln = raw.decode("utf-8", "replace")
                    if (":trace:reg:" in ln or ":trace:file:" in ln) and not _DEEP_KEEP.search(ln):
                        continue
                    if _RELAY_NOISE.search(ln):
                        continue
                    keep.append(ln)
                text = "".join(keep)
                if len(text) > head + tail:
                    text = text[:head] + "\n…\n" + text[-tail:]
                return text
            if size - offset <= head + tail:
                return fh.read().decode("utf-8", "replace")
            first = fh.read(head).decode("utf-8", "replace")
            fh.seek(max(offset, size - tail))
            return first + "\n…\n" + fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


_REG_LINE = re.compile(r'^([0-9a-f]+):trace:reg:NtOpenKeyEx (?:\(([^,]+),L"([^"]*)"|<- (\(nil\)|0x[0-9a-f]+))')


def _mark_missing_files(text: str, prefix: Path) -> str:
    """A "look closer" run, reduced to what matters: after each request to open an existing file that does not
    exist in the test copy (matched without regard to case, as Windows does) a line
    ``<thread>:ezgd:missing-file L"<path>"``, after each registry key that was not there
    ``<thread>:ezgd:missing-key L"<key>"``. The request lines themselves are dropped — thousands of them pushed
    the DLL loads out of the kept evidence."""
    dosdev = prefix / "pfx" / "dosdevices"
    listing: dict[Path, dict[str, str]] = {}

    def exists(win: str) -> bool | None:
        if len(win) < 3 or win[1] != ":":
            return None
        base = dosdev / (win[0].lower() + ":")
        if not base.exists():
            return None
        cur = base.resolve()
        for part in [x for x in win[3:].split("\\") if x]:
            if part in (".", ".."):
                return None
            names = listing.get(cur)
            if names is None:
                try:
                    names = {n.lower(): n for n in os.listdir(cur)}
                except OSError:
                    names = {}
                listing[cur] = names
            real = names.get(part.lower())
            if real is None:
                return False
            cur = cur / real
        return True

    out, seen = ["0000:ezgd:keys-traced\n"], set()
    pending: dict[str, str] = {}
    for ln in text.splitlines(True):
        if ":trace:reg:" in ln:
            rm = _REG_LINE.match(ln)
            if rm is not None and rm.group(3) is not None:
                pending[rm.group(1)] = rm.group(3)
            elif rm is not None:
                key = pending.pop(rm.group(1), None)
                if key is not None and rm.group(4) == "(nil)":
                    out.append(f'{rm.group(1)}:ezgd:missing-key L"{key}"\n')
            continue
        m = _OPEN_EXISTING.match(ln)
        if m is None:
            if ":trace:file:" not in ln:
                out.append(ln)
            continue
        tid, win = m.group(1), m.group(2).replace("\\\\", "\\")
        if (tid, win.lower()) in seen:
            continue
        seen.add((tid, win.lower()))
        if exists(win) is False:
            out.append(f'{tid}:ezgd:missing-file L"{win}"\n')
    return "".join(out)


ADDON_LOGS = ("ue4ss/UE4SS.log", "UE4SS.log", "BepInEx/LogOutput.log", "MelonLoader/Latest.log", "ReShade.log")
GAMELOG = "ezgd-gamelog: "
_LOG_NAME = re.compile(r"(\.log$|\.err$|^traceback\.txt$|^errors?\.txt$|^crash.*\.txt$|^hs_err_pid\d+\.log$|"
                       r"(^|[_\-. ])(log|error|crash|debug|output|console|exception|trace|report)s?([_\-. ]|\.txt$))", re.I)
_NOT_LOG = re.compile(r"(readme|license|licence|changelog|credits|eula|steam_appid|dlllist|mods\.txt|"
                      r"vkd3d-proton\.cache|\.cache$|^dd_|^msi[0-9a-f]+\.log$|setupapi|winetricks)", re.I)
_LOG_EXT = (".log", ".txt", ".err", ".out")


def run_logs(exe: Path, prefix: Path | None, since: float, per_file: int = 64_000, limit: int = 10) -> str:
    """What the game (any engine) and its mod loaders wrote into log files during a run — in its folders and its
    Windows user folders of ``prefix`` — each as ``ezgd-gamelog: <file>`` and its last lines. Source's
    console.log, Godot's, Ren'Py's traceback.txt, CryEngine's Game.log, REDengine's logs, Java's hs_err_pid…, a
    launcher's error.log: the game's own words about why it stopped."""
    import os as _os
    from ezgd.platform.proton import game_binary_dirs
    roots: list[tuple[Path, int]] = []
    if exe.name:
        dirs = game_binary_dirs(exe)
        roots += [(dirs[0], 3)] + [(d, 2) for d in dirs[1:]]
    if prefix is not None:
        users = prefix / "pfx" / "drive_c" / "users" / "steamuser"
        roots += [(users / "AppData" / "Local", 5), (users / "AppData" / "LocalLow", 5),
                  (users / "AppData" / "Roaming", 4), (users / "Documents", 5), (users / "Temp", 2)]
    found: list[tuple[float, Path]] = []
    seen = 0
    for root, depth in roots:
        if not root.is_dir():
            continue
        base = len(root.parts)
        for d, subdirs, files in _os.walk(root):
            seen += len(files)
            if seen > 150_000:
                break
            if len(Path(d).parts) - base >= depth:
                subdirs[:] = []
            subdirs[:] = [x for x in subdirs if x.lower() not in ("paks", "movies", "content", "microsoft", "nvidia",
                                                                  "shadercache", "pipelinecaches", ".sentry-native")]
            for f in files:
                if not f.lower().endswith(_LOG_EXT) or not _LOG_NAME.search(f) or _NOT_LOG.search(f):
                    continue                          # (text logs only; installers' own logs are not the game's)
                p = Path(d) / f
                try:
                    st = p.stat()
                except OSError:
                    continue
                if st.st_mtime >= since and 0 < st.st_size:
                    found.append((st.st_mtime, p))
    out = []
    for _mt, p in sorted(found, reverse=True)[:limit]:
        try:
            with open(p, "rb") as fh:
                fh.seek(max(0, p.stat().st_size - per_file))
                text = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        out.append(f"{GAMELOG}{p}\n{text}")
    return "\n".join(out)


_OF_INI_CACHE: dict[str, tuple[float, list]] = {}      # game folder → (when, OnlineFix.ini files found)


class LibraryManager:
    on_game_exit = None          # (entry_id, exit code, seconds) after every game run — the fix follow-up
    # the problem the user reported ("no_sound", "controller", "slow"), while the assistant tests for it: each test
    # run then watches for that problem (ezgd.library.probes) instead of only "did it keep running"
    trial_symptom = ""
    trial_watch = 0                # seconds every test may run (a game that quits at random later than a test)

    @property
    def trial_evidence(self) -> dict[int, dict[int, dict]]:
        """entry id → trial number → that test run's log text, exit code, seconds (latest session only)."""
        if "_trial_evidence" not in self.__dict__:
            self._trial_evidence = {}
        return self._trial_evidence

    def __init__(self, repo: LibraryRepository, games: GameRepository, settings, paths: AppPaths,
                 emit: Callable[[str, Any], None], recover: bool = True):
        """``recover``: clean up after an app that did not end cleanly (frozen games, a forced controller layout) —
        only the app itself; play mode runs next to it and must not thaw the games its quick menu froze."""
        self.repo = repo
        self.games = games
        self.settings = settings
        self.paths = paths
        self.emit = emit
        self._protons: list[steam.ProtonInstall] | None = None
        self.before_play = None
        self.script_trial: int | None = None
        self._processes: dict[int, Any] = {}
        self._installers: dict[int, dict] = {}       # entry id → running installer (repack setup.exe)
        self._steam_seen: dict[int, dict] = {}       # games running through Steam (play mode), last seen
        self._launch_info: dict[int, dict] = {}      # Proton used / overlay loaded, per running game
        self.closing = False                        # the app is shutting down: nothing new is started
        self._no_meter: set[int] = set()            # games MangoHud crashed in a test: their tests run without it
        self._suspended: dict[int, dict] = {}        # frozen games: {"at": monotonic, "pids": [...]}
        self.controller_log = controller_log.Timeline(paths.logs)
        self._last_devices: dict[int, dict] = {}
        self._pad_offline: set[int] = set()
        self._pad_expected: set[int] = set()   # virtual pad seen, opted in or requested this session
        self._pad_retry: tuple[int, float, int] | None = None  # game, next attempt, delay
        self._layout_later: dict[int, tuple] = {}    # started before Steam ran: (log, plan) for their layout
        self._frozen_seconds: dict[int, float] = {}  # time a running game spent frozen (not playtime)
        if recover:
            self.thaw_leftovers()
        try:                                     # this computer's mark on the save backups it makes (saves.py)
            from ezgd.platform import machine
            saves.set_owner(machine.profile().get("id") or "", paths.config / "backup-key")
        except Exception:
            log.exception("save backups: no owner key")
        self.input_layout = steaminput.Forced(paths.data / "steam-input-forced",
                                              root=lambda: self.steam_root(), trace=self.controller_log.record)
        if recover and self.input_layout.left_over() and steaminput.enabled():   # forced by an app that crashed
            log.info("handing Steam's controller layout back (left forced by the last session)")
            try:
                self.input_layout.hand_back()
            except Exception:
                log.exception("could not hand the controller layout back to Steam")

    # ----------------------------------------------------------- environment
    def steam_root(self) -> Path | None:
        return steam.find_steam_root(self.settings.settings.steam_root or None)

    def protons(self, refresh: bool = False) -> list[steam.ProtonInstall]:
        if IS_WINDOWS:
            return []
        if self._protons is None or refresh:
            from ezgd.library import dxlayers
            self._protons = steam.find_proton_versions(self.steam_root()) \
                + dxlayers.variants(self.paths.data / "proton-variants")     # (with another DXVK / VKD3D)
        return self._protons

    def forget_protons(self) -> None:
        """Another Steam folder was chosen: look for its Proton versions the next time they are needed."""
        self._protons = None

    def environment(self) -> dict:
        root = self.steam_root()
        protons = []
        for p in self.protons():
            rt = steam.find_runtime(root, p.require_tool_appid)
            protons.append({"name": p.name, "protonfixes": p.has_protonfixes,
                            "runtime": rt.name if rt else None, "needs_runtime": bool(p.require_tool_appid)})
        return {"steam_root": str(root) if root else None,
                "steam_users": steam.steam_users(root) if root else [],
                "protons": [p.name for p in self.protons()], "proton_details": protons,
                "wine": bool(shutil.which("wine")), "winetricks": bool(shutil.which("winetricks")),
                "linux": IS_LINUX}

    def _proton_for(self, e: LibraryEntry) -> steam.ProtonInstall | None:
        name = e.proton_version or self.settings.settings.proton_version or None
        protons = self.protons()
        return next((p for p in protons if p.name == name), protons[0] if protons else None)

    def prefix_dir(self, entry_id: int) -> Path:
        return self.paths.prefixes / f"game-{entry_id}"

    SHADER_CACHE_GB = 20

    def shader_cache_dir(self, entry_id: int) -> Path:
        return self.paths.data / "shadercache" / f"game-{entry_id}"

    def shader_cache_env(self, entry_id: int) -> dict[str, str]:
        """The GPU driver's shader cache for this game alone, large and never cleaned up by the driver: shaders
        are built once and kept. Games started by the app all shared the driver's one cache (755 MB here), whose
        size limit made big games push each other's shaders out — and build them again on every start. (Steam
        does the same for its own games: steamapps/shadercache/<id>.) NVIDIA reads __GL_SHADER_DISK_CACHE_*,
        AMD / Intel (Mesa) MESA_SHADER_CACHE_*. The game's own caches (Unreal's pipeline caches …) live in its
        prefix and move with its saves when it gets another prefix."""
        d = self.shader_cache_dir(entry_id)
        try:
            (d / "nvidia").mkdir(parents=True, exist_ok=True)
            (d / "mesa").mkdir(parents=True, exist_ok=True)
        except OSError:
            return {}
        size = self.SHADER_CACHE_GB << 30
        return {"__GL_SHADER_DISK_CACHE": "1", "__GL_SHADER_DISK_CACHE_PATH": str(d / "nvidia"),
                "__GL_SHADER_DISK_CACHE_SIZE": str(size), "__GL_SHADER_DISK_CACHE_SKIP_CLEANUP": "1",
                "MESA_SHADER_CACHE_DIR": str(d / "mesa"), "MESA_SHADER_CACHE_MAX_SIZE": f"{self.SHADER_CACHE_GB}G"}

    # ---------------------------------------------------------------- CRUD
    def all(self) -> list[LibraryEntry]:
        entries = self.repo.all()
        for e in entries:
            if e.status is not LibraryStatus.EXTRACTING:
                path = e.install_path or e.download_path
                if path and not self._present(path) and e.status is not LibraryStatus.BROKEN:
                    e.status = LibraryStatus.BROKEN
                    self.repo.update(e)
                elif e.status is LibraryStatus.BROKEN and path and self._present(path):
                    # back as what it was — a game that was only downloaded (an archive, the parts of one) came back
                    # "extracted", and a multi-part set marked so was never extracted when its last part came in
                    e.status = (LibraryStatus.INSTALLED if e.executable else LibraryStatus.EXTRACTED) \
                        if e.install_path else LibraryStatus.DOWNLOADED
                    self.repo.update(e)
        return entries

    @staticmethod
    def _present(path: str) -> bool:
        """Are an entry's files there? A multi-part set's download path names its first part from the start: while
        other parts come in first, the set is there — not "missing files"."""
        p = Path(path)
        if p.exists():
            return True
        from ezgd.installation import volumes
        v = volumes.volume_info(p.name)
        style = {".rar": "oldrar", ".zip": "spanzip"}.get(p.suffix.lower())
        key = v.set_key if v is not None else f"{p.stem.lower()}|{style}" if style else None
        return key is not None and bool(volumes.set_status(p.parent, key).have)

    def get(self, entry_id: int) -> LibraryEntry:
        e = self.repo.get(entry_id)
        if e is None:
            raise LibraryError("Library entry not found.")
        return e

    def import_folder(self, title: str, folder: Path, game_id: str | None = None) -> LibraryEntry:
        """Register a game the user already has on disk (no files are moved)."""
        folder = Path(folder)
        if not folder.exists():
            raise LibraryError(f"{folder} does not exist")
        game = self.games.get(game_id) if game_id else None
        e = LibraryEntry(title=title.strip() or folder.name, game_id=game_id, source=game.source if game else None,
                         cover_url=game.cover_url if game else None,
                         status=LibraryStatus.EXTRACTED if folder.is_dir() else LibraryStatus.DOWNLOADED)
        if folder.is_dir():
            e.install_path = str(folder)
        else:
            e.download_path = str(folder)
        e = self.repo.insert(e)
        self.emit("library_changed", e.id)
        return e

    def relocate(self, entry_id: int, folder: str) -> LibraryEntry:
        """Change the saved location without moving files or trusting a replacement binary."""
        e = self.get(entry_id)
        root = Path(folder)
        if not folder or not root.is_dir() or root.resolve() in (Path.home().resolve(), Path(root.resolve().anchor)):
            raise LibraryError("Choose the folder containing this game.")
        if self.is_running(entry_id) or e.status is LibraryStatus.EXTRACTING or e.release.get("updating"):
            raise LibraryError("Wait for the game, installation or update to finish first.")
        if e.executable:
            exe = Path(e.executable)
            if not (exe.is_file() and is_within(exe, root)):
                relative = exe.name
                if e.install_path and exe.is_relative_to(e.install_path):
                    relative = exe.relative_to(e.install_path)
                candidate = root / relative
                if candidate.is_file() and is_within(candidate, root):
                    e.executable = str(candidate)
                else:
                    e.executable = None
                e.executable_trusted = False
        e.install_path = str(root)
        e.status = LibraryStatus.INSTALLED if e.executable else LibraryStatus.EXTRACTED
        self.repo.update(e)
        self.emit("library_changed", e.id)
        return e

    def duplicates(self, entry: LibraryEntry | int) -> list[LibraryEntry]:
        if not isinstance(entry, LibraryEntry):
            entry = self.get(int(entry))
        return self.repo.duplicates_of(entry)

    def update(self, entry_id: int, **changes) -> LibraryEntry:
        e = self.get(entry_id)
        for k, v in changes.items():
            if k == "launch_method":
                v = LaunchMethod(v)
            elif k == "status":
                v = LibraryStatus(v)
            elif k == "launch_args":
                v = str(v or "").strip()
                try:
                    launcher.validate_launch_options(v)     # reject options that cannot run before saving
                except launcher.LaunchError as exc:
                    raise LibraryError(str(exc)) from exc
            elif k == "steam_app_id":
                v = int(v) if v not in (None, "", 0, "0") else None
                if v is not None and not (0 < v < 2**32):
                    raise LibraryError("Steam App IDs are positive numbers.")
            elif k == "compat":
                cfg = CompatConfig.from_dict(v)
                if cfg.dll_overrides:
                    try:
                        cfg.dll_overrides = validate_overrides(cfg.dll_overrides)
                    except ValueError as exc:
                        raise LibraryError(str(exc)) from exc
                cfg.options = [o for o in cfg.options if o in OPTIONS_BY_KEY]
                v = cfg.to_dict()
            elif k not in ("title", "proton_version", "notes", "install_path"):
                raise LibraryError(f"field {k} cannot be changed directly")
            setattr(e, k, v)
        self.repo.update(e)
        self.emit("library_changed", e.id)
        return e

    # ----------------------------------------------------------- executables
    def candidates(self, entry_id: int) -> list[Candidate]:
        e = self.get(entry_id)
        root = Path(e.install_path or e.download_path or "")
        if not root.exists():
            return []
        hint = None
        if e.game_id:
            g = self.games.get(e.game_id)
            hint = g.extra.get("launch_exe_hint") if g else None
        return rank(find_executables(root), root if root.is_dir() else root.parent, e.title, hint)

    def set_executable(self, entry_id: int, exe: Path | str) -> LibraryEntry:
        return self._set_executable(self.get(entry_id), exe)

    def _set_executable(self, e: LibraryEntry, exe: Path | str) -> LibraryEntry:
        exe = Path(exe)
        if not exe.is_file():
            raise LibraryError(f"{exe} is not a file")
        st = e.setup or {}
        if st.get("state") in ("pending", "installing") and st.get("root") and e.id not in self._installers \
                and not is_within(exe, st["root"]):
            # the repack was installed some other way (its setup.exe run by hand): the game is there now
            game_dir = exe.parent
            for _ in range(3):                         # Game/bin/x.exe, Game/Binaries/Win64/x.exe → Game
                if game_dir.name.lower() in ("bin", "bin64", "bin32", "binaries", "win64", "win32", "x64", "x86",
                                             "system", "engine") and game_dir.parent != game_dir:
                    game_dir = game_dir.parent
            e.setup = {**st, "state": "installed", "installed_to": str(game_dir), "installed_at": time.time(),
                       "manual": True}
            if not e.install_path or is_within(e.install_path, st["root"]):
                e.install_path = str(game_dir)
        e.executable = str(exe)
        e.executable_trusted = False         # a new executable must be confirmed again
        if not e.install_path:
            e.install_path = str(exe.parent)
        self.repo.update(e)
        self._auto_onlinefix_overrides(e)
        self.emit("library_changed", e.id)
        return self.get(e.id)

    AUTO_EXE_MARGIN = 20.0

    def auto_executable(self, entry_id: int) -> str | None:
        """After extracting: pick the game's executable when one clearly stands out, so Play works straight away.
        Nothing is run (Play still asks once before the first start). Returns the file name, or None when unsure."""
        try:
            e = self.get(entry_id)
            if e.executable and Path(e.executable).is_file() and \
                    (not e.install_path or is_within(e.executable, e.install_path)):
                e.status = LibraryStatus.INSTALLED       # chosen before (e.g. a fix put into a Steam game): kept
                self.repo.update(e)
                self._auto_onlinefix_overrides(e)
                self.emit("library_changed", e.id)
                return Path(e.executable).name
            cands = [c for c in self.candidates(entry_id) if c.kind in ("game", "launch script")]
            if not cands or cands[0].kind != "game" or cands[0].score <= 0:
                return None
            if len(cands) > 1 and cands[0].score - cands[1].score < self.AUTO_EXE_MARGIN:
                return None                              # two close candidates: the user chooses
            self.mark_installed(entry_id, executable=cands[0].path)
        except Exception as exc:
            log.info("auto-choosing the executable for entry %s failed: %s", entry_id, exc)
            return None
        log.info("auto-chose %s for library entry %s (score %.0f)", cands[0].path, entry_id, cands[0].score)
        return cands[0].path.name

    def mark_installed(self, entry_id: int, install_path: Path | str | None = None,
                       executable: Path | str | None = None) -> LibraryEntry:
        e = self.get(entry_id)
        if install_path:
            p = Path(install_path)
            if not p.is_dir():
                raise LibraryError(f"{p} is not a folder")
            e.install_path = str(p)
        if executable:
            # Keep the chosen root on this entry. Reloading it would default to the executable's subfolder.
            e.status = LibraryStatus.INSTALLED
            return self._set_executable(e, executable)
        if not e.install_path:
            raise LibraryError("Choose the installation folder first.")
        e.status = LibraryStatus.INSTALLED
        self.repo.update(e)
        self.emit("library_changed", e.id)
        return e

    def allow_execute(self, entry_id: int) -> None:
        """Set the executable bit on a native Linux binary (only after explicit user consent)."""
        e = self.get(entry_id)
        if not e.executable:
            raise LibraryError("No executable selected.")
        p = Path(e.executable)
        os.chmod(p, p.stat().st_mode | 0o100)

    # --------------------------------------------------------------- launch
    def _proton_name_for(self, e: LibraryEntry, plan) -> str | None:
        if not plan.description or not e.executable or not e.executable.lower().endswith((".exe", ".bat", ".msi")):
            return None
        p = self._proton_for(e)
        return p.name if p is not None and plan.description.startswith(p.name) else None

    def setup_snapshot(self, e: LibraryEntry, plan) -> str:
        """The exact setup of a launch, one line in the game's log: the assistant compares runs that worked with
        ones that failed (ezgd.library.history)."""
        import json as _json
        from ezgd.library import history
        p = self._proton_for(e) if self._proton_name_for(e, plan) else None
        build = None
        if p is not None:
            try:
                build = (Path(p.path) / "version").read_text("utf-8", "replace").strip()[:80] or None
            except OSError:
                build = None
        cfg = e.compat_config
        d = plan.description or ""
        from ezgd.library import repair_state
        snap = {**repair_state.system_changes(e), "proton": p.name if p else None, "proton_build": build, "executable": e.executable,
                "launch_args": e.launch_args or "", "fixes": sorted(cfg.fixes), "options": sorted(cfg.options),
                "dll_overrides": cfg.dll_overrides, "use_runtime": cfg.use_runtime, "protonfixes": cfg.protonfixes,
                "through_steam": "through Steam" in d,
                "overlay": "full" if ("Shift+Tab" in d or "overlay loaded" in d) else
                "friends list" if "friends list only" in d else "off",
                "controller_profile": e.controller_profile, "controller_layout": e.controller_layout or 0,
                "kernel": os.uname().release if hasattr(os, "uname") else None}
        return history.SETUP_MARK + _json.dumps(snap, separators=(",", ":"))

    def pin_current_protons(self) -> int:
        """Before a new Proton is added: every Windows game without its own choice keeps the Proton it uses now
        (a new GE-Proton can sort first and would otherwise become every game's Proton)."""
        protons = self.protons(refresh=True)
        default = (self.settings.settings.proton_version or (protons[0].name if protons else None))
        if not default:
            return 0
        n = 0
        for e in self.repo.all():
            if not e.proton_version and e.executable and e.executable.lower().endswith((".exe", ".bat", ".msi")):
                e.proton_version = default
                self.repo.update(e)
                n += 1
        if n:
            log.info("kept %s for %d game(s) before installing a new Proton", default, n)
        return n

    WORKED_SECONDS = 120          # a game that ran this long with a Proton keeps that Proton

    def remember_working_proton(self, e: LibraryEntry, proton: str | None, played: int) -> None:
        """Games with no Proton chosen keep the one they worked with: installing a newer Proton (e.g. GE-Proton
        from Settings, which may sort first) must not silently change a game that works."""
        if proton and not e.proton_version and played >= self.WORKED_SECONDS:
            e.proton_version = proton
            log.info("%s worked with %s — kept for it", e.title, proton)

    def _spawn(self, plan: launcher.LaunchPlan, log_path: Path | None = None):
        """Every game, test start, installer and tool goes through here: none once the app is closing (a "Fix my
        game" test started a game while the app shut down, and it ran on with nothing to stop it)."""
        if self.closing:
            raise LibraryError("The app is closing — nothing new is started.")
        return launcher.spawn(plan, log_path)

    def overlay_available(self) -> str | None:
        """Why the Steam overlay will not be in the next game (``None``: it will be)."""
        if not self.settings.settings.steam_overlay:
            return "switched off"
        if not IS_LINUX:
            return "only on Linux"
        if steam.overlay_env(self.steam_root()) is None:
            return "Steam is not installed"
        if not steam.is_steam_running():
            return "start Steam first"
        return None

    def _add_overlay(self, plan: launcher.LaunchPlan, e: LibraryEntry | None = None) -> None:
        """The Steam overlay in a game started by the app: Steam's own overlay libraries, no shortcut needed."""
        if e is not None and "no_steam_overlay" in e.compat_config.fixes:
            return                               # switched off for this game on the Fixes screen
        if plan.description.startswith("via Steam") or "gameoverlayrenderer" in os.environ.get("LD_PRELOAD", ""):
            return                               # Steam starts it (shortcut / play mode): Steam adds it itself
        if self.overlay_available() is not None:
            return
        root = self.steam_root()
        env = steam.overlay_env(root, plan.env.get("LD_PRELOAD") or os.environ.get("LD_PRELOAD", ""))
        if env:
            full = False
            fake = self.onlinefix_app_id(e) if e is not None and self.talks_to_steam_itself(e) else None
            if fake:                                 # OnlineFix: the app it plays as (see onlinefix_app_id)
                env.update(SteamGameId=str(fake), SteamOverlayGameId=str(fake))
                full = True
            elif e is not None and e.executable and root is not None and not self.talks_to_steam_itself(e):
                exe, opts, appid = self._runner_shortcut(e)
                if steam.has_shortcut(root, appid, exe, opts):   # Steam knows this game: the full overlay
                    gid = str(steam.shortcut_rungameid(appid))
                    env.update(SteamGameId=gid, SteamOverlayGameId=gid)
                    full = True
            plan.env = {**plan.env, **env}
            plan.description += " · Steam overlay (Shift+Tab)" if full else " · Steam overlay (friends list only)"

    def launch_plan(self, entry_id: int, overrides: dict | None = None, *, trial_entry=None) -> launcher.LaunchPlan:
        """Build the command for an entry; ``overrides`` previews unsaved Properties changes."""
        e = trial_entry or self.get(entry_id)
        o = overrides or {}
        exe = o.get("executable", e.executable)
        if not exe:
            raise LibraryError("Select the game's executable first.")
        method = LaunchMethod(o.get("launch_method", e.launch_method))
        app_id = o.get("steam_app_id", e.steam_app_id)
        if "compat" in o:
            e.compat = CompatConfig.from_dict(o["compat"]).to_dict()
        e.executable = exe
        fx = fixes.FixEffects({}, [], [], []) if IS_WINDOWS else fixes.effects(self._context(e))
        of_env = {} if IS_WINDOWS else self.onlinefix_env(e)
        if of_env:
            fx.env = {**of_env, **(fx.env or {})}
        plan = launcher.build_plan(
            Path(exe), method=method, args=o.get("launch_args", e.launch_args), protons=self.protons(),
            proton_name=o.get("proton_version", e.proton_version) or self.settings.settings.proton_version or None,
            steam_root=self.steam_root(), prefix_dir=Path(o["prefix_dir"]) if o.get("prefix_dir") else
            self.prefix_dir(e.id),
            steam_shortcut_appid=e.steam_shortcut_appid, steam_app_id=int(app_id) if app_id else None,
            compat=e.compat_config, game_root=Path(e.install_path) if e.install_path else None,
            log_dir=self.paths.logs, fix_env=fx.env, fix_wrappers=fx.wrappers, fix_args=fx.args,
            fix_notes=fx.notes, steam_client=self.talks_to_steam_itself(e))
        if IS_LINUX:
            from ezgd.platform import ez_proton
            if (plan.runner_name == ez_proton.NAME
                    and "EZ_PROTON_FIX=" not in (o.get("launch_args", e.launch_args) or "")
                    and "EZ_PROTON_FIX" not in plan.env):
                from ezgd.library import ez_updates
                plan.ez_profile = ez_updates.match(self.paths.data, app_id, exe)
                if plan.ez_profile:
                    plan.env["EZ_PROTON_FIX"] = plan.ez_profile["profile"]
                    plan.description += f" · game profile {plan.ez_profile['revision']}"
        if IS_LINUX:                               # its shaders: built once, kept (see shader_cache_env)
            cache = self.shader_cache_env(e.id)
            plan.env = {**cache, **plan.env}             # (the game's own launch options and fixes still win)
            if plan.env.get("PRESSURE_VESSEL_FILESYSTEMS_RW"):
                plan.env["PRESSURE_VESSEL_FILESYSTEMS_RW"] += ":" + str(self.shader_cache_dir(e.id))
        live = self._mangohud_env(e)
        if live:
            plan.env = {**plan.env, **live}
        if IS_LINUX and launcher.is_windows_binary(Path(exe)) and "WINEDEBUG" not in plan.env and not plan.env.get("PROTON_LOG"):
            # error pop-ups' text goes into the game's log (ezgd.library.errorbox) — the assistant reads it
            plan.env = {**plan.env, "WINEDEBUG": errorbox.PLAY_WINEDEBUG}
        return plan

    # ------------------------------------------------------------ MangoHud, live
    def mangohud_conf(self, entry_id: int) -> Path:
        return self.paths.data / "mangohud" / f"game-{entry_id}.conf"

    def _mangohud_env(self, e: LibraryEntry) -> dict:
        """Every game starts with MangoHud loaded (when it is installed) but hidden unless switched on, reading its
        own config file: switching MangoHud on or off then shows / hides it over the running game at once (MangoHud
        reloads a config file that changes). Vulkan games — Proton's DirectX too."""
        if os.name == "nt" or not shutil.which("mangohud"):
            return {}
        if self.measuring(e.id):                   # "runs badly": this session's frame times are logged
            try:
                conf = probes.logging_conf(self.paths.data / "measure" / f"game-{e.id}.conf", self.measure_dir(e.id),
                                           20, 900, self._user_mangohud_conf(),
                                           visible="mangohud" in e.compat_config.fixes)
                return {"MANGOHUD": "1", "MANGOHUD_CONFIGFILE": str(conf)}
            except OSError as exc:
                log.info("measuring %s could not be set up: %s", e.title, exc)
        if not getattr(self.settings.settings, "mangohud_live", True):
            return {}
        conf = self._write_mangohud_conf(e.id, "mangohud" in e.compat_config.fixes)
        return {"MANGOHUD": "1", "MANGOHUD_CONFIGFILE": str(conf)} if conf else {}

    # ------------------------------------------------------------ "runs badly": measuring a real session
    def measure_dir(self, entry_id: int) -> Path:
        return self.paths.data / "measure" / f"game-{entry_id}"

    def measure_next_session(self, entry_id: int, on: bool = True) -> bool:
        """Log the frame times of this game's next play session (a test run only sees its menu). One session:
        cleared once a log of it exists (``play_measurement``). False when MangoHud is not installed."""
        flag = self.paths.data / "measure" / f"next-{entry_id}"
        if not on:
            flag.unlink(missing_ok=True)
            return False
        if not shutil.which("mangohud"):
            return False
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text(str(time.time()))
        return True

    def measuring(self, entry_id: int) -> bool:
        return (self.paths.data / "measure" / f"next-{entry_id}").exists()

    def play_measurement(self, entry_id: int) -> dict | None:
        """The newest measured play session (ezgd.library.probes.read_log + when), clearing the request it answered."""
        found = probes.newest_log(self.measure_dir(entry_id))
        if found is None:
            return None
        perf = probes.read_log(found)
        if perf is None:
            return None
        flag = self.paths.data / "measure" / f"next-{entry_id}"
        try:
            if flag.exists() and found.stat().st_mtime > float(flag.read_text() or 0):
                flag.unlink()                      # (that session was measured)
            perf["at"] = found.stat().st_mtime
        except (OSError, ValueError):
            pass
        return perf

    def _user_mangohud_conf(self) -> str:
        p = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "MangoHud" / "MangoHud.conf"
        try:
            return p.read_text("utf-8", "replace")
        except OSError:
            return ""

    def _write_mangohud_conf(self, entry_id: int, visible: bool) -> Path | None:
        """The game's MangoHud config: the user's own MangoHud.conf, shown or hidden (``no_display``). Written in
        place (MangoHud watches the file itself, not its folder)."""
        conf = self.mangohud_conf(entry_id)
        base = ""
        for p in (Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "MangoHud" / "MangoHud.conf",):
            try:
                base = p.read_text("utf-8", "replace")
                break
            except OSError:
                continue
        lines = [ln for ln in base.splitlines() if ln.strip().split("=", 1)[0].strip() != "no_display"]
        if not visible:
            lines.append("no_display")
        text = "\n".join(lines).strip() + "\n"
        try:
            conf.parent.mkdir(parents=True, exist_ok=True)
            if not conf.exists() or conf.read_text("utf-8", "replace") != text:
                with open(conf, "w", encoding="utf-8") as fh:
                    fh.write(text)
            return conf
        except OSError as exc:
            log.info("MangoHud config for entry %s could not be written: %s", entry_id, exc)
            return None

    def set_mangohud(self, entry_id: int, on: bool) -> dict:
        """MangoHud on / off for this game: from its next start, and over it right now if it runs with MangoHud
        loaded (it was started with "MangoHud ready" on)."""
        enabled = {s["key"] for s in self.fixes_for(entry_id) if s["enabled"]}
        enabled = (enabled | {"mangohud"}) if on else (enabled - {"mangohud"})
        self.set_fixes(entry_id, sorted(enabled))
        live = self.is_running(entry_id) and self.mangohud_conf(entry_id).exists()
        self._write_mangohud_conf(entry_id, on)
        return {"on": on, "live": live}

    # ---------------------------------------------------------------- fixes
    def _context(self, e: LibraryEntry) -> fixes.GameContext:
        exe = Path(e.executable) if e.executable and Path(e.executable).is_file() else None
        return fixes.GameContext(e, exe, advisor._log_text(self.prefix_dir(e.id)) if exe else "")

    def fixes_for(self, entry_id: int) -> list[dict]:
        e = self.get(entry_id)
        ctx = self._context(e)
        return [s.as_dict() for s in fixes.catalog(ctx)]

    def set_fixes(self, entry_id: int, enabled: list[str]) -> LibraryEntry:
        e = self.get(entry_id)
        cfg = fixes.apply_selection(self._context(e), set(enabled))
        return self.update(entry_id, compat=cfg.to_dict())

    def enable_fix(self, entry_id: int, key: str) -> LibraryEntry:
        current = {s["key"] for s in self.fixes_for(entry_id) if s["enabled"]}
        return self.set_fixes(entry_id, sorted(current | {key}))

    def switch_fix(self, entry_id: int, key: str, on: bool) -> LibraryEntry:
        if on:
            return self.enable_fix(entry_id, key)
        current = {s["key"] for s in self.fixes_for(entry_id) if s["enabled"]}
        return self.set_fixes(entry_id, sorted(current - {key}))

    def preview(self, entry_id: int, overrides: dict | None = None) -> dict:
        try:
            plan = self.launch_plan(entry_id, overrides)
        except (LibraryError, launcher.LaunchError) as exc:
            return {"ok": False, "error": str(exc), "warnings": []}
        args = (overrides or {}).get("launch_args", self.get(entry_id).launch_args)
        why = self.overlay_available()
        if "no_steam_overlay" in self.get(entry_id).compat_config.fixes:
            why = "off for this game"
        if self.settings.settings.steam_overlay and IS_LINUX:
            plan.description += " · Steam overlay" + (f" ({why})" if why else "")
        return {"ok": True, "description": plan.description, "command": launcher.display_command(plan),
                "warnings": launcher.launch_option_warnings(args)}

    # Wine debug channels for a diagnostic launch: errors from every component, DLL loading (module addresses
    # for crash locations) and exceptions — enough to explain a crash without flooding the log
    # (not warn+file: GE-Proton's "Disabling case insensitive search" warning has no line end — they pile up in
    # Wine's debug buffer until Wine aborts with "debugstr buffer overflow"; Expedition 33 died after 1 s with it)
    DIAGNOSTIC_WINEDEBUG = "err+all,warn+module,+loaddll,+seh,+msgbox,fixme-all"
    # DXVK's own log, into the run's log only (Proton sets DXVK_LOG_LEVEL=none; "none" as the path: no file is
    # written into the game's folder): its version, device and swap chain say how far the graphics got
    GRAPHICS_LOG_ENV = {"DXVK_LOG_LEVEL": "info", "DXVK_LOG_PATH": "none"}
    # "look closer": every registry lookup and every file the game asks for (huge — its own log, condensed after;
    # which requested files did not exist is worked out from the test copy itself: trace+file, not warn+file)
    DEEP_WINEDEBUG = ",+reg,trace+file,+relay"
    # … and who ended the game or started another program: Wine traces just these calls (RelayInclude, set in the
    # test copy only) with the address they were called from — "OnlineFix64.dll called ExitProcess(1)", "the
    # launcher started …\Game-Win64-Shipping.exe and quit"
    RELAY_CALLS = ("ExitProcess;RtlExitUserProcess;TerminateProcess;NtTerminateProcess;exit;_exit;abort;"
                   "CreateProcessW;CreateProcessA;ShellExecuteW;ShellExecuteA;ShellExecuteExW")

    def launch(self, entry_id: int, confirmed: bool, diagnostic: bool = False) -> launcher.LaunchPlan:
        """Start the game. ``confirmed`` must be True when the executable is not trusted yet.

        ``diagnostic`` adds Wine's error/DLL/exception logging for the debugging assistant (same launch otherwise).
        """
        if getattr(self, "script_trial", None) == entry_id:
            raise LibraryError("Wait for the script test to finish before playing.")
        e = self.get(entry_id)
        if not e.executable_trusted and not confirmed:
            raise LibraryError("Launching this executable needs your confirmation first.")
        if self.is_running(entry_id):
            raise LibraryError(f"{e.title} is already running.")
        if self.before_play:
            self.before_play()
        switched = None if IS_WINDOWS else self.ensure_prefix_for(e)
        if switched:
            self.emit("notify", ("Separate prefix for this Proton", switched))
        plan = self.launch_plan(entry_id)
        self._add_overlay(plan, e)
        self._launch_info[entry_id] = {"proton": self._proton_name_for(e, plan),
                                       "overlay": "Steam overlay" in plan.description}
        if diagnostic and IS_LINUX:
            plan.env = {**plan.env, **self.GRAPHICS_LOG_ENV, "WINEDEBUG": self.DIAGNOSTIC_WINEDEBUG}
            plan.description += " · diagnostic run"
        log_path = self.paths.logs / f"game-{e.id}.log"
        from ezgd.library import history
        history.trim(log_path)
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} {plan.description}\n"
                     f"{self.setup_snapshot(e, plan)}\n{launcher.display_command(plan)}\n")
        if plan.pre:
            self.emit("game_state", {"id": e.id, "running": False, "preparing": True})
            launcher.run_pre_launch(plan, log_path)       # raises LaunchError if an `&&` step fails
        with open(log_path, "rb") as fh:
            start = fh.seek(0, 2)
        prepared = None
        if IS_LINUX:
            self._trace_start(e.id, "direct")
            try:
                prepared = self._prepare_controller(e, plan)
            except Exception:
                log.exception("controller readiness check failed")
                if e.id in self.input_layout.watched:
                    self.input_layout.end(e.id)
        try:
            if self.before_play:  # Prefix setup and controller preparation can outlast the launch cooldown.
                self.before_play()
            proc = self._spawn(plan, log_path)
        except Exception as exc:
            if IS_WINDOWS:
                with contextlib.suppress(OSError), open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(f"\nWindows launch failed: {exc}\n")
            self._input_layout_ended(e.id)
            raise
        self._processes[e.id] = (proc, time.monotonic(), plan, log_path)
        if diagnostic and IS_LINUX:
            self._watch_error_box(e.id, proc, log_path, start)
        if prepared:
            self._probe_layout(e, log_path, *prepared)
        else:
            self._game_input_layout(e, log_path, plan)
        e.executable_trusted = True
        e.last_played_at = time.time()
        e.play_count += 1
        self.repo.update(e)
        self.emit("game_state", {"id": e.id, "running": True})
        self.emit("library_changed", e.id)
        return plan

    # Proton settings with which GE-Proton / Proton-CachyOS ignore Steam's virtual controller (their winebus:
    # "ignoring steam input virtual controller" with PROTON_NO_STEAMINPUT, which their script also sets for SDL
    # input and for Wine's Wayland driver) — the only way a Steam Controller reaches a game
    HIDES_STEAM_INPUT = (("PROTON_NO_STEAMINPUT", "Without Steam Input"),
                         ("PROTON_PREFER_SDL", "Controllers through SDL"), ("PROTON_USE_SDL", "Controllers through SDL"),
                         ("PROTON_ENABLE_WAYLAND", "Native Wayland"), ("PROTON_USE_WAYLAND", "Native Wayland"))
    LAYOUT_ACK = 3.0           # how long Steam may take to switch to a layout asked for (it took ~50-100 ms)
    PAD_WAIT = 0.6             # … and to make its virtual pad for it (~50 ms; a pad of the layout before goes in ~30)

    def controller_layouts(self, e: LibraryEntry, env: dict, windows: bool, proton_dir=None) -> dict:
        """Which controller layout the app asks Steam for while ``e`` runs (see steaminput): ``layouts`` — Steam
        app ids to try, best first, each as (id, what it is); empty: none, Steam chooses by the focused window —,
        ``valve`` (a Valve controller is connected: games cannot read it themselves, they need Steam's virtual pad),
        ``why`` and ``warn`` (why a Steam Controller will do nothing in this game; "" if nothing is known).
        ``env``: the game's launch environment; ``windows``: it runs through Proton (``proton_dir``)."""
        valve = bool(steam.valve_controllers())
        out: dict = {"layouts": [], "valve": valve, "why": "", "warn": ""}
        app = str(env.get("SteamAppId") or "")
        if app not in ("", "0"):
            out["why"] = f"it runs as Steam app {app}: Steam gives it that app's own layout"
            return out
        spacewar = (steaminput.GAME_LAYOUT, "Spacewar's layout (480)")
        hidden = ""
        if windows and proton_dir:
            from ezgd.platform import proton
            hidden = next((label for var, label in self.HIDES_STEAM_INPUT
                           if str(env.get(var, "")).strip() not in ("", "0")
                           and proton.proton_supports(proton_dir, "PROTON_NO_STEAMINPUT")), "")
        if e.controller_profile == "native":
            out["why"] = "native profile selected"
            return out
        if not valve and e.controller_profile != "steam":
            if self.talks_to_steam_itself(e):
                out["why"] = "Steam gives it Spacewar's layout by itself (it signs in as Spacewar); the game reads " \
                             "its controller itself"
                return out
            out["layouts"] = [spacewar]
            out["why"] = "it keeps Steam's desktop layout (stick = mouse) out of the game, which reads its " \
                         "controller itself"
            return out
        if hidden:
            out["layouts"] = [spacewar]
            out["warn"] = (f"“{hidden}” is on for {e.title}, and with it {Path(proton_dir).name} ignores Steam's "
                           "controller — a Steam Controller does nothing in the game. Turn it off on the game's Fixes "
                           "screen.")
            return out
        if e.controller_profile == "steam":
            target = self._preferred_layout(e)
            if target:
                out["layouts"] = [(target, f"selected Steam layout ({target})")]
                out["own"] = True
                out["why"] = "Steam gamepad profile selected"
            else:
                out["warn"] = "Select an available Steam shortcut in Controller diagnostics or add this game to Steam."
                out["why"] = "selected Steam shortcut unavailable"
            return out
        mine, others = self._layout_options(e)
        out["layouts"] = [(a, f"the game's own layout in Steam ({a})") for a, _n in mine] + \
            [(a, f"the layout of {n or 'another game'}'s Steam shortcut ({a})") for a, n in others] + [spacewar]
        out["own"] = bool(mine)
        out["why"] = "a Valve controller: the game needs Steam's virtual pad"
        return out

    def _choice(self, e, plan):
        windows = bool(e.executable) and launcher.is_windows_binary(Path(e.executable))
        proton = self._proton_for(e) if windows else None
        return self.controller_layouts(e, dict(plan.env) if plan is not None else {}, windows,
                                       proton.path if proton is not None else None)

    def _prepare_controller(self, e, plan, *, via_steam=False, shortcut=None):
        """Before spawn, give games that enumerate once a chance to see a virtual pad.
        Steam play mode already has its own layout. Never force a second one from the runner.
        """
        if self.closing or not IS_LINUX or not steaminput.enabled() or not self.settings.settings.steam_input_layout:
            return None
        if str(plan.env.get("SteamAppId") or "0") != "0":
            self.controller_log.record(e.id, "native")
            return None
        if e.controller_profile == "native":
            self.controller_log.record(e.id, "native")
            return None
        valve = bool(steam.valve_controllers())
        if e.controller_profile != "steam" and not valve and not (via_steam and shortcut and
                              (steaminput.opted_in(self.steam_root(), shortcut) or 0) & steaminput.OTHERS):
            return None
        root = self.steam_root()
        if not root or not steam.is_steam_running():
            self.controller_log.record(e.id, "offline")
            return None
        self.controller_log.record(e.id, "check", pads=len(steaminput.virtual_pads()))
        prepared = None
        if not via_steam:
            choice = self._choice(e, plan)
            if choice["warn"] or not choice["layouts"]:
                return None
            target = choice["layouts"][0][0]
            if target == steaminput.GAME_LAYOUT:
                self.controller_log.record(e.id, "missing")
                return None
            since = steaminput.log_size(root)
            self.controller_log.record(e.id, "request", layout=target, own=choice.get("own"))
            self.input_layout.start(e.id, target)
            prepared = (choice, root, since)
        ready = self._steam_made_pad()
        self.controller_log.record(e.id, "ready" if ready else "timeout")
        if (ready or e.controller_profile == "steam") and not via_steam:
            self._pad_expected.add(e.id)
        return prepared

    def _game_input_layout(self, e: LibraryEntry, log_path: Path, plan: launcher.LaunchPlan | None = None) -> None:
        """A game started here that Steam does not know keeps Steam's desktop layout on the controller (the stick
        moves the mouse, the game gets no gamepad), and one that signs in as Spacewar gets Valve's layout for
        Spacewar (nothing at all): Steam is told which layout to use until it ends (see controller_layouts). Whether
        Steam switched — and, for a Valve controller, made its virtual pad — is read back from Steam and written to
        the game's log; a layout without a gamepad is not kept for a Valve controller."""
        if not (IS_LINUX and steaminput.enabled()):
            return
        if e.controller_profile == "native":
            return
        if e.controller_profile == "steam":
            self._pad_expected.add(e.id)
        if not steam.is_steam_running():
            self.controller_log.record(e.id, "deferred")
            self._layout_later[e.id] = (log_path, plan)       # asked for once Steam runs (see reap)
            return
        if not self.settings.settings.steam_input_layout:
            self.controller_log.record(e.id, "disabled")
            self.input_layout.watch(e.id)
            return
        choice = self._choice(e, plan)
        if choice["warn"]:
            self.controller_log.record(e.id, "blocked" if choice["layouts"] else "missing")
            self.emit("notify", (f"Check Steam Input for {e.title}", choice["warn"]))
        if not choice["layouts"]:
            self.input_layout.watch(e.id)
            self._note_layout(e, log_path, f"nothing asked of Steam: {choice['why']}")
            return
        root = self.steam_root()
        since = steaminput.log_size(root)
        try:
            self.controller_log.record(e.id, "request", layout=choice["layouts"][0][0], own=choice.get("own"))
            self.input_layout.start(e.id, choice["layouts"][0][0])
        except Exception:
            log.exception("could not switch Steam's controller layout")
            return
        self._probe_layout(e, log_path, choice, root, since)

    def _probe_layout(self, e, log_path, choice, root, since):
        threading.Thread(target=self._check_layout, args=(e, log_path, choice, root, since), daemon=True,
                         name=f"steam-input-{e.id}").start()

    def _check_layout(self, e: LibraryEntry, log_path: Path, choice: dict, root, since: int) -> None:
        """Steam's answer to the layouts asked for ``e``, one after the other until one does: Steam switched (else
        it knows no controller to switch — nothing to judge, the first stays asked for) and, for a Valve
        controller, made its virtual pad. None making one: the first is kept and the player told what helps."""
        layouts, notes = choice["layouts"], []
        needs_pad = choice["valve"] or e.controller_profile == "steam"
        start, padded = since, None
        for k, (appid, label) in enumerate(layouts):
            if k:
                since = steaminput.log_size(root)
                if not self.input_layout.retarget(e.id, appid):
                    return                         # (the game ended, or another game's layout is Steam's now)
                self.controller_log.record(e.id, "request", layout=appid)
            took = steaminput.took(root, since, appid, wait=self.LAYOUT_ACK)
            if e.id not in self.input_layout.watched:
                return
            self.controller_log.record(e.id, "silent" if took is None else "accepted" if took else "rejected",
                                       layout=appid)
            if took is None:
                notes.append(f"Steam logged no switch to {label} (no controller of Steam's is on, or Steam Input "
                             "is off for it)")
                if k:
                    self.input_layout.retarget(e.id, layouts[0][0])
                break
            if not took:
                got = sorted({a for _c, a in steaminput.activations(root, since)})
                notes.append(f"Steam did not take {label} (switched to {got})")
                continue
            if not needs_pad:
                notes.append(f"Steam switched the controller to {label}: {choice['why']}")
                break
            if self._steam_made_pad():
                notes.append(f"Steam Controller: {label} — Steam made a gamepad for it")
                self.controller_log.record(e.id, "present", layout=appid)
                padded = appid
                break
            self.controller_log.record(e.id, "no_pad", layout=appid)
            notes.append(f"{label} makes no gamepad")
        else:
            if needs_pad and self.input_layout.retarget(e.id, layouts[0][0]):
                notes.append(f"kept {layouts[0][1]}")
            if needs_pad:
                self.emit("notify", (f"No gamepad from Steam in {e.title}", (
                    f"In Steam, choose a gamepad layout for “{e.title}” (its controller settings) and start it "
                    "again — Steam's layout for it sends no gamepad, so a Steam Controller does nothing in the "
                    "game." if choice.get("own") else
                    "Add the game to Steam (its ⋯ menu → Add to Steam) and start it again — Steam then gives it a "
                    "gamepad layout of its own. Until then a Steam Controller does nothing in the game.")))
        self._note_layout(e, log_path, "; ".join(notes))
        if padded not in (None, steaminput.GAME_LAYOUT) and self.talks_to_steam_itself(e):
            self._pad_after_sign_in(e, log_path, root, start, bool(choice.get("own")))

    SIGN_IN_WAIT = 120.0       # s an OnlineFix game may take to sign in to Steam (its launcher, a slow disk)

    def _pad_after_sign_in(self, e: LibraryEntry, log_path: Path, root, since: int, own: bool) -> None:
        """An OnlineFix game started here signs in to Steam as Spacewar a few seconds in — and Steam then turned a
        friend's Steam Controller's virtual pad off for the rest of the game, the game's own layout forced or not
        (see pad_needs_steam): the controller did nothing in the game, and the log said "Steam made a gamepad". Steam's
        answer to the sign-in goes into the game's log, and a pad taken away is told to the player with what helps."""
        end = time.monotonic() + self.SIGN_IN_WAIT
        seen = off = False
        while not seen:
            if time.monotonic() >= end or not self.is_running(e.id):
                return
            time.sleep(0.5)
            seen, off, since = steaminput.signed_in(root, since)
        gone = 0
        for _check in range(2):                    # (a pad Steam makes again in between counts as kept)
            time.sleep(1.5)
            if not self.is_running(e.id):
                return
            gone += not steaminput.virtual_pads()
            off = off or steaminput.signed_in(root, since)[1]
        if gone < 2:
            self._note_layout(e, log_path, "Steam kept the gamepad after the game signed in to it as Spacewar (480)")
            return
        self.controller_log.record(e.id, "mapped_off" if off else "lost")
        self._note_layout(e, log_path, "Steam took the gamepad away when the game signed in to it as Spacewar (480)"
                          + (" (\"mapping uses xinput : false\")" if off else "")
                          + " — it keeps one only in OnlineFix games it starts itself")
        self.emit("notify", (f"No gamepad from Steam in {e.title}", (
            f"{e.title} signs in to Steam as Spacewar, and Steam then takes a Steam Controller's gamepad away unless "
            "Steam started the game itself. " + (
                "Start it through Steam to play it with the controller: Play does that while Settings → “Full Steam "
                "overlay” is on (and the Steam overlay is not switched off for the game on its Fixes screen)."
                if own else "Add it to Steam (its ⋯ menu → Add to Steam) and start it again: Play then starts it "
                "through Steam, which keeps the gamepad."))))

    def _steam_made_pad(self) -> bool:
        """Does Steam's virtual pad exist a moment after the switch? (The pad of the layout before goes within
        ~30 ms of a switch to one without, a new one comes within ~50 ms.)"""
        time.sleep(0.25)
        end = time.monotonic() + self.PAD_WAIT - 0.25
        while True:
            if steaminput.virtual_pads():
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(0.05)

    @staticmethod
    def _note_layout(e: LibraryEntry, log_path: Path, note: str) -> None:
        log.info("game %s: %s", e.id, note)
        try:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(f"ezgd:steam-input {note}\n")
        except OSError:
            pass

    def hold_input_layout(self, entry_id: int) -> int:
        """The quick menu is about to take the focus over this game: Steam keeps the game's own controller layout
        while it is open (see steaminput — the menu's focus made Steam take away the virtual pad the game reads, and
        bring a new one back afterwards). Only when Steam has the game's layout now and a virtual pad to keep (a
        layout that sends keys has none: the menu then gets Steam's desktop layout, as before). Returns the token for
        let_go_input_layout (0: nothing held)."""
        if not (IS_LINUX and steaminput.enabled()) or entry_id in self._suspended or not self.is_running(entry_id):
            return 0
        if self.get(entry_id).controller_profile == "native":
            return 0
        if self.input_layout.games:
            return 0                                       # forced already: kept through the menu anyway
        root = self.steam_root()
        app = steaminput.game_layout_now(root)
        pads = steaminput.virtual_pads()
        if app is None or not pads:
            log.info("quick menu over game %s: Steam's layout left alone (%s)", entry_id,
                     "Steam has no game layout now" if app is None else "no virtual pad to keep")
            return 0
        t = time.monotonic()
        token = self.input_layout.hold(entry_id, app)
        self.controller_log.record(entry_id, "held", layout=app)
        log.info("quick menu over game %s: Steam keeps its layout (app %s, pads %s) while the menu is open "
                 "(%.0f ms)", entry_id, app, ", ".join(pads), (time.monotonic() - t) * 1000)
        return token

    def let_go_input_layout(self, token: int) -> bool:
        """The quick menu is gone: the layout it kept is released (Steam follows the focus again)."""
        held = self.input_layout.held
        if not token or held is None:
            return False
        running = self.is_running(held[0])
        others = [i for i in self.running_ids() if i != held[0]]
        done = self.input_layout.let_go(token, running=running, others=bool(others))
        if done:
            log.info("quick menu closed: Steam follows the focus again (game %s %s)", held[0],
                     "goes on" if running else "ended")
        return done

    def _trace_start(self, eid: int, event: str) -> None:
        state = controller_log.devices()
        self._last_devices[eid] = state
        settings = self.settings.settings
        self.controller_log.record(eid, event, **state, enabled=settings.steam_input_layout and steaminput.enabled(),
                                   overlay=settings.own_overlay, through_steam=settings.launch_through_steam)

    def _layout_options(self, e):
        root = self.steam_root()
        if not root:
            return [], []
        return steam.layout_shortcuts(root, entry_id=e.id, title=e.title, game_exe=e.executable,
                                      game_dir=e.install_path)

    def set_controller_profile(self, entry_id: int, mode: str, layout: int | None = None) -> None:
        if mode not in ("auto", "native", "steam"):
            raise LibraryError("Unknown controller profile.")
        if self.is_running(entry_id):
            raise LibraryError("Close the game before changing its controller profile.")
        e = self.get(entry_id)
        if mode == "steam" and layout is not None:
            mine, others = self._layout_options(e)
            if type(layout) is not int or layout not in dict(mine + others):
                raise LibraryError("That Steam shortcut is no longer available. Reopen the controller settings.")
        org = dict(e.organize or {})
        org.pop("controller", None)
        org.pop("layout", None)
        if mode != "auto":
            org["controller"] = mode
        if mode == "steam" and layout is not None:
            org["layout"] = layout
        e.organize = org
        self.repo.update(e)
        self.emit("library_changed", entry_id)

    def _preferred_layout(self, e):
        mine, others = self._layout_options(e)
        if e.controller_layout:
            return e.controller_layout if e.controller_layout in dict(mine + others) else None
        return mine[0][0] if mine else None

    def controller_status(self, entry_id: int) -> dict:
        e = self.get(entry_id)
        root = self.steam_root()
        mine, others = self._layout_options(e)
        settings = self.settings.settings
        target = self.input_layout.games.get(entry_id)
        retry = self._pad_retry
        return dict(controller_log.devices(), steam=steam.is_steam_running(), running=self.is_running(entry_id),
                    enabled=settings.steam_input_layout and steaminput.enabled(), overlay=settings.own_overlay,
                    through_steam=settings.launch_through_steam, layout=target, own=len(mine),
                    profile=e.controller_profile, preferred=e.controller_layout, options=mine + others,
                    fallback=len(others), opt_in=steaminput.opted_in(root, mine[0][0]) if mine else None,
                    delay=max(0, round(retry[1] - time.monotonic())) if retry and retry[0] == entry_id else None,
                    events=self.controller_log.recent(entry_id))

    def _controller_target(self, entry_id: int) -> int | None:
        # Prefer a working layout found by the launch probe. A late connection can arrive after
        # launch selected the desktop-suppression layout (480), which makes no virtual gamepad.
        e = self.get(entry_id)
        if e.controller_profile == "native":
            return None
        if e.controller_profile == "steam":
            return self._preferred_layout(e)
        current = self.input_layout.games.get(entry_id)
        if current and current != steaminput.GAME_LAYOUT:
            return current
        shortcut = (self._steam_seen.get(entry_id) or {}).get("shortcut")
        if shortcut:
            return int(shortcut)
        mine, others = self._layout_options(e)
        if mine:
            return mine[0][0]
        if others and steam.valve_controllers():
            # Same fallback as a Valve pad already present at launch.
            self.controller_log.record(entry_id, "fallback", layout=others[0][0])
            return others[0][0]
        return None

    def recover_controller(self) -> None:
        """Check for a missing Steam gamepad, even if Steam logged a successful layout switch."""
        if self.closing or not self.settings.settings.steam_input_layout or not steaminput.enabled():
            self._pad_retry = None
            return
        active = self.input_layout.watched.difference(self._suspended)
        if len(active) != 1 or self.input_layout.held:
            self._pad_retry = None
            return
        eid = next(iter(active))
        state = controller_log.devices()
        previous = self._last_devices.get(eid, {})
        if state != previous:
            self._last_devices[eid] = state
            event = "changed"
            if bool(state["pads"]) != bool(previous.get("pads")):
                event = "present" if state["pads"] else "lost"
            self.controller_log.record(eid, event, **state)
        if state["pads"]:
            self._pad_offline.discard(eid)
            self._pad_expected.add(eid)
            self._pad_retry = None
            return
        if eid not in self._pad_expected and not state["valve"]:
            self._pad_retry = None
            return
        item = self._processes.get(eid)
        if item and str(item[2].env.get("SteamAppId") or "0") != "0":
            self._pad_retry = None
            return  # Steam manages the game's native input actions
        now = time.monotonic()
        if eid in self._pad_offline:
            if not steam.is_steam_running():
                return
            self._pad_offline.discard(eid)
            self._pad_retry = (eid, now, 6)
        elif self._pad_retry and self._pad_retry[0] == eid and (
                set(state["valve"]).difference(previous.get("valve", [])) or
                len(state["devices"]) > len(previous.get("devices", []))):
            self._pad_retry = (eid, now, 6)
        if not self._pad_retry or self._pad_retry[0] != eid:
            self.controller_log.record(eid, "waiting", delay=6)
            self._pad_retry = (eid, now + 6, 6)  # let the initial layout probe or a brief switch finish
            return
        _, due, delay = self._pad_retry
        if now < due:
            return
        self._pad_retry = (eid, now + delay, min(45, delay * 2))
        if not self.is_running(eid):
            return
        if not steam.is_steam_running():
            self._pad_offline.add(eid)
            self._pad_retry = None
            self.controller_log.record(eid, "offline")
            return
        target = self._controller_target(eid)
        if not target:
            self.controller_log.record(eid, "missing", delay=delay)
            return
        if not steaminput.virtual_pads() and self.input_layout.reconnect(eid, target):
            self.controller_log.record(eid, "retry", layout=target, delay=delay)
            log.info("game %s: Steam gamepad missing, requested layout %s again", eid, target)

    def reconnect_controller(self, entry_id: int) -> str:
        """Explicit retry, also for third-party controllers managed through Steam Input."""
        if not self.settings.settings.steam_input_layout or not steaminput.enabled():
            raise LibraryError("Enable controller layouts in Settings first.")
        if self.closing or not self.is_running(entry_id) or entry_id in self._suspended:
            raise LibraryError("Resume the game before reconnecting the controller.")
        if self.get(entry_id).controller_profile == "native":
            raise LibraryError("Native input is selected for this game. Change it in Controller diagnostics.")
        if not steam.is_steam_running():
            self.controller_log.record(entry_id, "offline")
            raise LibraryError("Open Steam and connect your controller first.")
        target = self._controller_target(entry_id)
        if not target:
            self.controller_log.record(entry_id, "missing")
            raise LibraryError("Add this game to Steam and choose a Gamepad layout for its shortcut first.")
        self.controller_log.record(entry_id, "manual", layout=target)
        if not self.input_layout.reconnect(entry_id, target):
            raise LibraryError("This game does not currently own the controller layout.")
        self._pad_expected.add(entry_id)
        self._pad_offline.discard(entry_id)
        self._pad_retry = None
        if self._steam_made_pad():
            self.controller_log.record(entry_id, "present", layout=target)
            return "Steam has a virtual gamepad. Return to the game to test it."
        self.controller_log.record(entry_id, "no_pad", layout=target)
        raise LibraryError("Steam has no virtual gamepad yet. Check Steam Input and the Gamepad template in Steam.")

    def _input_layout_ended(self, entry_id: int, how: str = "") -> None:
        """A game ended: a forced layout goes back to Steam with the last one — via the desktop layout when no game
        of the app is left (Steam keeps a forced layout until an X11 focus change otherwise)."""
        try:
            if self._last_devices.pop(entry_id, None) is not None:
                self.controller_log.record(entry_id, "exit")
            self._pad_offline.discard(entry_id)
            self._pad_expected.discard(entry_id)
            if self._pad_retry and self._pad_retry[0] == entry_id:
                self._pad_retry = None
            others = [i for i in self.running_ids() if i != entry_id]
            if self.input_layout.end(entry_id, desktop=not others):
                log.info("game %s%s ended: Steam chooses the controller layout again", entry_id, how)
        except Exception:
            log.exception("could not hand the controller layout back to Steam")

    BOX_CLOSE_AFTER = 2.0          # seconds an error pop-up of a diagnostic run stays before the game is closed
    REPAINT_FROM, REPAINT_EVERY, REPAINT_QUIET = 10, 3, 3     # s: a quiet test game is asked to draw (platform.repaint)
    SCREEN_LOOKS = (5, 10, 15, 20, 25, 30, 35, 40)     # seconds into a test / diagnostic run when the game's screen is read

    def _watch_error_box(self, entry_id: int, proc, log_path: Path, start: int) -> None:
        """A diagnostic run: when the game opens an error pop-up, its text is in the log — close the game, so the
        assistant analyses the run right away (instead of the game waiting on the pop-up)."""
        def close() -> None:
            time.sleep(self.BOX_CLOSE_AFTER)
            if proc.poll() is None:
                try:
                    self.stop(entry_id)
                except Exception:
                    log.exception("closing the game after its error failed")

        def watch() -> None:
            box = _BoxWatch(log_path, start)
            began = time.monotonic()
            looks = list(self.SCREEN_LOOKS) + [70, 110]
            while proc.poll() is None:
                if box.seen() and box.found:
                    log.info("game %s showed an error box: %s", entry_id, "; ".join(box.messages()))
                    close()
                    return
                if box.notice:                         # not an error: the player presses OK and the game goes on
                    log.info("game %s showed a notice (not an error) — waiting for OK", entry_id)
                    box.notice = False
                if looks and time.monotonic() - began >= looks[0]:
                    looks.pop(0)                       # errors drawn by the game itself (not Wine's)
                    if screenread.stopped_on_error(screenread.look(log_path)):
                        close()
                        return
                time.sleep(0.5)
        threading.Thread(target=watch, daemon=True, name=f"errorbox-{entry_id}").start()

    # ------------------------------------------------------- running games
    def is_running(self, entry_id: int) -> bool:
        item = self._processes.get(entry_id)
        if item is not None and item[0].poll() is None:
            return True
        return steamrun.read_marker(self.running_dir, entry_id) is not None

    def running_ids(self) -> list[int]:
        # (a snapshot: launches, stops and the reaper change the dict from other threads — "changed size during
        #  iteration" otherwise)
        return sorted({i for i in list(self._processes) if self.is_running(i)}
                      | set(steamrun.sessions(self.running_dir)))

    @property
    def running_dir(self) -> Path:
        return self.paths.data / "running"

    def _steam_input_layout(self, entry_id: int, info: dict | None = None) -> None:
        """A game Steam started for play mode: Steam knows it (its shortcut) and gives it the shortcut's layout —
        Steam's gamepad template, or the one the player chose in Steam — by focus, its overlay included; Steam's
        choices are logged while it runs. Except an OnlineFix game: its window is Spacewar to Steam (it signs in as
        480), and Steam switched from the shortcut's layout it had readied to Valve's layout for Spacewar — no
        gamepad for any controller Steam drives in it (Steam hides the real one from games it starts). Measured in
        Steam's logs (Slay the Spire 2, 2026-10-13). Its shortcut's layout is kept while it runs: for a Valve
        controller, and for others when Steam Input is on for them in that game (Steam's opt-in mask); otherwise the
        game reads its controller itself and Steam's choice is left alone."""
        if not (IS_LINUX and steaminput.enabled() and self.steam_root() is not None):
            return
        shortcut = int((info or {}).get("shortcut") or 0)
        try:
            e = self.get(entry_id)
        except LibraryError:
            e = None
        if e is not None and e.controller_profile == "native":
            self.controller_log.record(entry_id, "native")
            return
        if e is not None and self.settings.settings.steam_input_layout:
            if e.controller_profile == "steam":
                self._pad_expected.add(entry_id)
                target = self._preferred_layout(e)
                if target:
                    self.controller_log.record(entry_id, "request", layout=target)
                    self.input_layout.start(entry_id, target)
                else:
                    self.controller_log.record(entry_id, "missing")
                    self.input_layout.watch(entry_id)
                return
            signs_in = self.talks_to_steam_itself(e)
            if not shortcut and signs_in:                                       # (play mode of an older version)
                mine, _others = steam.layout_shortcuts(self.steam_root(), entry_id=e.id, title=e.title)
                shortcut = mine[0][0] if mine else 0
            mask = steaminput.opted_in(self.steam_root(), shortcut) if shortcut else None
            self.controller_log.record(entry_id, "shortcut", shortcut=shortcut, opt_in=mask)
            if (mask or 0) & steaminput.OTHERS:
                self._pad_expected.add(entry_id)
            if not signs_in:
                self.input_layout.watch(entry_id)
                return
            valve = bool(steam.valve_controllers())
            if shortcut and (valve or (mask or 0) & steaminput.OTHERS):
                log.info("game %s (OnlineFix, started by Steam): keeping its shortcut's controller layout (%s), not "
                         "Spacewar's (%s)", entry_id, shortcut, "a Valve controller" if valve else
                         f"Steam Input on for other controllers in it: {mask:x}")
                self.controller_log.record(entry_id, "request", layout=shortcut)
                self.input_layout.start(entry_id, shortcut)
                return
            log.info("game %s (OnlineFix, started by Steam): Steam's choice left alone (%s)", entry_id,
                     "no shortcut found" if not shortcut else f"no Valve controller, Steam Input off for the others "
                     f"in it: {mask:x}" if mask is not None else "no Valve controller, no opt-in logged by Steam")
        self.input_layout.watch(entry_id)

    def _reap_steam(self) -> list[int]:
        """Games started through Steam: notice when they start and stop (play mode records the playtime)."""
        now = steamrun.sessions(self.running_dir)
        for eid, info in now.items():
            if eid not in self._steam_seen:
                self._steam_seen[eid] = info
                if IS_LINUX:
                    self._trace_start(eid, "steam")
                self._steam_input_layout(eid, info)
                self.emit("game_state", {"id": eid, "running": True, "steam": True})
        ended = [eid for eid in self._steam_seen if eid not in now]
        for eid in ended:
            self._input_layout_ended(eid, " (through Steam)")
            self._suspended.pop(eid, None)
            self._frozen_seconds.pop(eid, None)
            self._forget_suspension(eid)
            info = self._steam_seen.pop(eid)
            played = int(time.time() - float(info.get("started") or time.time()))
            if self.on_game_exit is not None:
                from ezgd.library import history
                try:
                    rs = history.runs(self.paths.logs / f"game-{eid}.log", limit=1)
                    self.on_game_exit(eid, rs[-1].exit_code if rs else None, played)
                except Exception:
                    log.exception("game exit follow-up failed")
            self.emit("game_state", {"id": eid, "running": False, "played": played, "steam": True})
            self.emit("library_changed", eid)
            self._auto_backup(eid, played)
        return ended

    def last_run_status(self, entry_id: int) -> dict:
        """How the last start went, for the Library's "it did not start — Diagnose" hint."""
        from ezgd.library import history
        log_path = self.paths.logs / f"game-{entry_id}.log"
        rs = history.runs(log_path, limit=1)
        if not rs or self.is_running(entry_id):
            return {"failed": False}
        r = rs[-1]
        e = self.get(entry_id)
        failed = r.failed and not self._reached_game(e, log_path)
        meaning = history.explain_exit(r.exit_code)
        return {"failed": failed, "seconds": r.seconds, "exit_code": r.exit_code, "started": r.started,
                "meaning": meaning[1] if meaning else None}

    def _reached_game(self, e: LibraryEntry, log_path: Path) -> bool:
        """The last run's logs show the game had loaded (so a quick exit was the player closing it)."""
        from ezgd.library import diagnose, history
        try:
            rs = history.runs(log_path, limit=1)
            text = rs[-1].text if rs else ""
            if e.executable:
                exe = Path(e.executable)
                name, eng = diagnose.engine_logs(exe, self.prefix_dir(e.id), diagnose.engine_of(exe))
                if name and time.time() - Path(name).stat().st_mtime < 600:     # written by this run
                    text += "\n" + eng[-200000:]
            return "game loaded" in history.phase(text).reached
        except Exception:
            return False

    def reap(self) -> list[int]:
        """Record playtime for games that exited. Called periodically by the core."""
        finished = self._reap_steam()
        for entry_id, (proc, started, plan, log_path) in list(self._processes.items()):
            code = proc.poll()
            if code is None:
                continue
            del self._processes[entry_id]
            if entry_id in self._installers:
                self._installer_exited(entry_id, self._installers.pop(entry_id), code, log_path)
                finished.append(entry_id)
                continue
            if plan.post:
                threading.Thread(target=launcher.run_post_exit, args=(plan, code, log_path),
                                 name=f"post-exit-{entry_id}", daemon=True).start()
            self._suspended.pop(entry_id, None)
            self._forget_suspension(entry_id)
            self._input_layout_ended(entry_id)
            played = int(time.monotonic() - started - self._frozen_seconds.pop(entry_id, 0.0))
            try:                                       # the debugging assistant reads this back
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(f"\n=== exited with code {code} after {played}s\n")
            except OSError:
                pass
            if self.on_game_exit is not None:
                try:
                    self.on_game_exit(entry_id, code, played)
                except Exception:
                    log.exception("game exit follow-up failed")
            e = self.repo.get(entry_id)
            info = self._launch_info.pop(entry_id, {})
            if e is not None:
                e.playtime_seconds += played
                e.last_played_at = time.time()
                from ezgd.library import crashes, ez_updates
                if (getattr(plan, "ez_profile", None) and played < 60 and code not in crashes.NORMAL_EXITS
                        and not self._reached_game(e, log_path)):
                    try:
                        if ez_updates.rollback(self.paths.data, plan.ez_profile):
                            self.emit("notify", ("EZ-Proton fix rolled back",
                                                 f"{e.title} exited during startup. The next launch skips this fix."))
                    except OSError:
                        log.exception("Could not roll back EZ-Proton profile")
                self.remember_working_proton(e, info.get("proton"), played)
                if not getattr(plan, "ez_profile", None) and info.get("overlay") and played < 20 and code not in (0, None) and \
                        "no_steam_overlay" not in e.compat_config.fixes and not self._reached_game(e, log_path):
                    # quit within seconds with Steam's overlay loaded: try the next start without it
                    cfg = e.compat_config
                    cfg.fixes = sorted(set(cfg.fixes) | {"no_steam_overlay"})
                    e.compat = cfg.to_dict()
                    self.emit("notify", ("Steam overlay switched off for this game",
                                         f"{e.title} stopped after {played}s with the Steam overlay loaded, so the next "
                                         "start is without it (Fixes → Steam overlay to turn it back on)."))
                self.repo.update(e)
            log.info("game %s exited with code %s after %ss", entry_id, code, played)
            if e is not None:
                self._auto_backup(entry_id, played)
            self.emit("game_state", {"id": entry_id, "running": False, "exit_code": code, "played": played})
            if code != 0 and played < 15:
                self.emit("notify", ("Game exited immediately",
                                     f"{e.title if e else 'The game'} stopped with code {code}. "
                                     f"Press Diagnose on its Library page to find out why."))
            self.emit("library_changed", entry_id)
            finished.append(entry_id)
        if self._layout_later:
            self._layout_once_steam_runs()
        return finished

    def _layout_once_steam_runs(self) -> None:
        """Games started while Steam was not running: their controller layout once it runs. (Without Steam a Steam
        Controller is read directly; Steam started during the game takes it over with its desktop layout.)"""
        for eid in [i for i in self._layout_later if not self.is_running(i)]:
            del self._layout_later[eid]
        if not self._layout_later or not steam.is_steam_running():
            return
        for eid, (log_path, plan) in list(self._layout_later.items()):
            del self._layout_later[eid]
            try:
                self._game_input_layout(self.get(eid), log_path, plan)
            except Exception:
                log.exception("could not ask Steam for game %s's controller layout", eid)

    def stop(self, entry_id: int) -> None:
        if entry_id in self._suspended:
            self.resume(entry_id)                    # a frozen game cannot react to being asked to quit
        item = self._processes.get(entry_id)
        if (item is None or item[0].poll() is not None) and steamrun.stop(self.running_dir, entry_id):
            return                                   # started through Steam: play mode stops it
        if item is None or item[0].poll() is not None:
            raise LibraryError("The game is not running.")
        launcher.terminate(item[0])
        self.reap()

    def _game_pids(self, entry_id: int) -> tuple[list[int], list[int]]:
        """(process groups, single processes) that belong to this running game: the group the app (or play mode)
        started it in, and every process working on the game's own prefix (Wine can leave the group)."""
        groups, pids = [], []
        item = self._processes.get(entry_id)
        if item is not None and item[0].poll() is None:
            groups.append(item[0].pid)
        info = steamrun.read_marker(self.running_dir, entry_id)
        if info and int(info.get("game") or 0) > 0:
            groups.append(int(info["game"]))
        if IS_LINUX:
            pids = _prefix_processes(self.prefix_dir(entry_id))
        return groups, pids

    @staticmethod
    def _alive(groups: list[int], pids: list[int]) -> bool:
        import signal as _signal
        for g in groups:
            try:
                os.killpg(g, 0)
                return True
            except (ProcessLookupError, PermissionError, OSError):
                pass
        for p in pids:
            try:
                os.kill(p, 0)
                if Path(f"/proc/{p}/stat").is_file() and \
                        Path(f"/proc/{p}/stat").read_text().split(") ")[-1].startswith("Z"):
                    continue                              # a zombie is gone (its parent collects it)
                return True
            except (ProcessLookupError, PermissionError, OSError):
                pass
        _ = _signal
        return False

    def stop_completely(self, entry_id: int, grace: float = 10.0) -> dict:
        """Close a game for good: ask it to quit (SIGTERM — it can still save), wait up to ``grace`` seconds, then
        force-stop whatever is left of it (SIGKILL), including Wine processes of its prefix that left the game's
        process group. Only the game's own processes are touched. Returns {"stopped": bool, "left": [pids]}."""
        import signal as _signal
        if os.name == "nt":
            item = self._processes.get(entry_id)
            if item is not None:
                launcher.terminate(item[0])
            steamrun.stop(self.running_dir, entry_id)
            self.reap()
            return {"stopped": not self.is_running(entry_id), "left": []}
        if entry_id in self._suspended:
            self.resume(entry_id)                    # frozen processes only see SIGTERM once they run again
        groups, pids = self._game_pids(entry_id)
        if not groups and not pids and not self.is_running(entry_id):
            return {"stopped": True, "left": []}
        log.info("stopping game %s completely (groups %s, prefix processes %s)", entry_id, groups, pids)
        for g in groups:
            try:
                os.killpg(g, _signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        for p in pids:
            try:
                os.kill(p, _signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            self.reap()
            g2, p2 = self._game_pids(entry_id)
            groups = sorted(set(groups) | set(g2))
            pids = sorted(set(pids) | set(p2))
            if not self._alive(groups, pids):
                break
            time.sleep(0.25)
        else:
            log.warning("game %s did not quit within %ss — force-stopping it", entry_id, grace)
            for _round in range(3):
                g2, p2 = self._game_pids(entry_id)
                for g in sorted(set(groups) | set(g2)):
                    try:
                        os.killpg(g, _signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
                for p in sorted(set(pids) | set(p2)):
                    try:
                        os.kill(p, _signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
                time.sleep(0.5)
                self.reap()
                if not self._alive(sorted(set(groups) | set(g2)), sorted(set(pids) | set(p2))):
                    break
        for _ in range(20):                          # play mode removes its marker when the game has gone
            self.reap()
            if not self.is_running(entry_id):
                break
            time.sleep(0.25)
        g3, p3 = self._game_pids(entry_id)
        left = [p for p in sorted(set(p3)) if self._alive([], [p])] + [g for g in g3 if self._alive([g], [])]
        stopped = not left and not self.is_running(entry_id)
        if not stopped:
            log.error("game %s: processes left after stopping: %s", entry_id, left)
        return {"stopped": stopped, "left": left}

    def has_steam_overlay(self, entry_id: int) -> bool:
        """Is Steam's overlay in this running game? The app loaded it, or Steam started the game and added it: one of
        the game's processes has Steam's overlay library preloaded."""
        if self._launch_info.get(entry_id, {}).get("overlay"):
            return True
        for pid in self.game_processes(entry_id):
            try:
                env = Path(f"/proc/{pid}/environ").read_bytes()
            except OSError:
                continue
            if b"gameoverlayrenderer" in env:
                return True
        return False

    def quick_menu_key(self, pid: int) -> bool:
        """Does Shift+Tab open the quick menu in the window of process ``pid``? In a running, not suspended game of the
        app, with our overlay on (Settings) — Steam's overlay in the game too: KWin takes the key for the menu before
        the game sees it, so Steam's overlay (which looks for its key inside the game) never opens on it. Off, Shift+Tab
        is Steam's."""
        if pid <= 1 or not self.settings.settings.own_overlay:
            return False
        for eid in self.running_ids():
            if eid in self._suspended or pid not in self.game_processes(eid):
                continue
            return True
        return False

    def steam_overlay_game_ids(self) -> set[str]:
        """The game ids Steam's overlay runs under in the app's running games (see steam_overlay_ids_by_game)."""
        return set().union(*self.steam_overlay_ids_by_game().values())

    def steam_overlay_ids_by_game(self) -> dict[int, set[str]]:
        """Per running game of the app, the game ids its Steam overlay runs under — what Steam's overlay windows are
        known by (steambridge.Bridge.guard_guide): ``SteamOverlayGameId`` / ``SteamGameId`` of each game process that
        has Steam's overlay library preloaded ("0": the overlay without a game id). Games without it are left out."""
        found: dict[int, set[str]] = {}
        for eid in self.running_ids():
            out: set[str] = set()
            for pid in self.game_processes(eid):
                try:
                    raw = Path(f"/proc/{pid}/environ").read_bytes()
                except OSError:
                    continue
                if b"gameoverlayrenderer" not in raw:
                    continue
                env = dict(x.split(b"=", 1) for x in raw.split(b"\0") if b"=" in x)
                if b"gameoverlayrenderer" not in env.get(b"LD_PRELOAD", b""):
                    continue
                ids = {env.get(k, b"").decode("ascii", "replace").strip()
                       for k in (b"SteamOverlayGameId", b"SteamGameId")}
                out |= {i for i in ids if i.isdigit()} or {"0"}
            if out:
                found[eid] = out
        return found

    # ------------------------------------------------- suspend / resume (quick menu)
    def game_processes(self, entry_id: int) -> list[int]:
        """Every process of this running game: the members of its process groups (the app's or play mode's) and
        whatever works on its own Proton prefix. Nothing else (never Steam itself, never other games)."""
        groups, pids = self._game_pids(entry_id)
        found = set(pids)
        want = {g for g in groups if IS_LINUX and g > 1 and g != os.getpgrp()}      # never the app's own group
        if want and IS_LINUX:
            for d in Path("/proc").iterdir():
                if not d.name.isdigit():
                    continue
                try:
                    stat = (d / "stat").read_text()
                    pgrp = int(stat.rsplit(")", 1)[1].split()[2])
                except (OSError, ValueError, IndexError):
                    continue
                if pgrp in want:
                    found.add(int(d.name))
        found.discard(os.getpid())
        return sorted(found)

    def session_seconds(self, entry_id: int) -> int | None:
        """How long the game has been played this session (frozen time left out); None when not running."""
        item = self._processes.get(entry_id)
        if item is not None and item[0].poll() is None:
            secs = time.monotonic() - item[1]
        else:
            info = steamrun.read_marker(self.running_dir, entry_id)
            if not info:
                return None
            secs = time.time() - float(info.get("started") or time.time())
        frozen = self._frozen_seconds.get(entry_id, 0.0)
        if entry_id in self._suspended:
            frozen += time.monotonic() - self._suspended[entry_id]["at"]
        return max(0, int(secs - frozen))

    def suspended_ids(self) -> list[int]:
        return sorted(i for i in list(self._suspended) if self.is_running(i))       # (a snapshot, as running_ids)

    def is_suspended(self, entry_id: int) -> bool:
        return entry_id in self._suspended

    def suspend(self, entry_id: int) -> dict:
        """Freeze a running game (SIGSTOP): it uses no processor or graphics time until resumed, and continues
        exactly where it was. Its memory stays in use. Only games the app started (directly or through Steam)."""
        import signal as _signal
        if os.name == "nt":
            raise LibraryError("Suspending games is not available on Windows yet.")
        if not self.is_running(entry_id):
            raise LibraryError("The game is not running.")
        if entry_id in self._suspended:
            return {"suspended": True, "pids": self._suspended[entry_id]["pids"]}
        pids = self.game_processes(entry_id)
        if not pids:
            raise LibraryError("The game's processes were not found.")
        stopped: list[int] = []
        for _round in range(4):                      # until no new process turns up (one may start meanwhile)
            new = [p for p in pids if p not in stopped]
            if not new:
                break
            for pid in new:
                try:
                    os.kill(pid, _signal.SIGSTOP)
                    stopped.append(pid)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            time.sleep(0.05)
            pids = self.game_processes(entry_id)
        running = [p for p in stopped if _proc_state(p) not in ("T", "t", "Z", "X", "")]
        log.info("game %s: frozen %s%s", entry_id, ", ".join(sorted({_proc_name(p) for p in stopped})),
                 f" — still running: {running}" if running else "")
        self._suspended[entry_id] = {"at": time.monotonic(), "pids": stopped}
        try:
            self.running_dir.mkdir(parents=True, exist_ok=True)
            (self.running_dir / f"suspended-{entry_id}.json").write_text(
                json.dumps({"pids": stopped, "since": time.time()}))
        except OSError:
            log.warning("could not note that game %s is suspended", entry_id)
        log.info("game %s suspended (%d processes frozen)", entry_id, len(stopped))
        self.emit("game_state", {"id": entry_id, "running": True, "suspended": True})
        return {"suspended": True, "pids": stopped}

    def resume(self, entry_id: int) -> dict:
        """Unfreeze a suspended game (SIGCONT): it carries on from the exact moment it was frozen."""
        info = self._suspended.pop(entry_id, None)
        pids = set(info["pids"]) if info else set()
        if self.is_running(entry_id):
            pids |= set(self.game_processes(entry_id))
        self._thaw(pids)
        self.input_layout.prefer(entry_id)          # (switched back from another game: its controller layout)
        if info:
            self._frozen_seconds[entry_id] = self._frozen_seconds.get(entry_id, 0.0) + \
                time.monotonic() - info["at"]
            log.info("game %s resumed after %.0f s", entry_id, time.monotonic() - info["at"])
        self._forget_suspension(entry_id)
        self.emit("game_state", {"id": entry_id, "running": self.is_running(entry_id), "suspended": False})
        return {"resumed": bool(info), "pids": sorted(pids)}

    def resume_all(self) -> None:
        """The app quits (or couch mode closes): no game may stay frozen without a way to resume it."""
        for entry_id in list(self._suspended):
            try:
                self.resume(entry_id)
            except Exception:
                log.exception("could not resume game %s", entry_id)

    @staticmethod
    def _thaw(pids) -> None:
        import signal as _signal
        for pid in pids:
            try:
                os.kill(int(pid), _signal.SIGCONT)
            except (ProcessLookupError, PermissionError, OSError, ValueError):
                pass

    def _forget_suspension(self, entry_id: int) -> None:
        try:
            (self.running_dir / f"suspended-{entry_id}.json").unlink(missing_ok=True)
        except OSError:
            pass

    def thaw_leftovers(self) -> None:
        """Games frozen by an app that then crashed: let them run again (they would hang forever otherwise)."""
        try:
            notes = list(self.running_dir.glob("suspended-*.json"))
        except OSError:
            return
        for note in notes:
            try:
                pids = json.loads(note.read_text()).get("pids") or []
                self._thaw(pids)
                log.info("resumed a game left frozen by the last session (%s)", note.name)
            except (OSError, ValueError):
                pass
            try:
                note.unlink()
            except OSError:
                pass

    # ------------------------------------------------------------ game volume
    def _streams(self, entry_id: int) -> list[dict]:
        """The game's sound streams (PipeWire / PulseAudio), found by its processes."""
        import shutil
        import subprocess
        if not shutil.which("pactl"):
            return []
        pids = {str(p) for p in self.game_processes(entry_id)}
        if not pids:
            return []
        try:
            from ezgd.platform.hostenv import host_env
            out = subprocess.run(["pactl", "-f", "json", "list", "sink-inputs"], capture_output=True, text=True,
                                 timeout=3, env=host_env()).stdout
            streams = json.loads(out or "[]")
        except (OSError, ValueError, subprocess.SubprocessError):
            return []
        return [st for st in streams if str((st.get("properties") or {}).get("application.process.id")) in pids]

    def game_volume(self, entry_id: int) -> int | None:
        """The game's own volume in percent (None when it has no sound playing that can be found)."""
        streams = self._streams(entry_id)
        if not streams:
            return None
        vals = []
        for st in streams:
            for ch in (st.get("volume") or {}).values():
                try:
                    vals.append(int(str(ch.get("value_percent", "")).rstrip("%")))
                except ValueError:
                    pass
        return round(sum(vals) / len(vals)) if vals else 100

    def set_game_volume(self, entry_id: int, percent: int) -> int | None:
        """Set the game's own volume (0–150 %): only its sound changes, nothing else on the computer."""
        import subprocess
        percent = max(0, min(150, int(percent)))
        streams = self._streams(entry_id)
        for st in streams:
            try:
                from ezgd.platform.hostenv import host_env
                subprocess.run(["pactl", "set-sink-input-volume", str(st["index"]), f"{percent}%"],
                               capture_output=True, timeout=3, env=host_env())
            except (OSError, subprocess.SubprocessError, KeyError):
                pass
        return percent if streams else None

    def stop_all(self) -> None:
        for entry_id in self.running_ids():
            try:
                launcher.terminate(self._processes[entry_id][0])
            except Exception:
                log.exception("could not stop game %s", entry_id)
        self.reap()

    # ------------------------------------------------------- compatibility
    def suggest_overrides(self, entry_id: int, exe: str | None = None) -> dict:
        e = self.get(entry_id)
        exe = exe or e.executable
        if not exe:
            raise LibraryError("Select the game's executable first.")
        s = suggest_dll_overrides(Path(exe))
        return {"overrides": s.overrides, "found": s.found, "onlinefix": s.onlinefix, "explanation": s.explanation}

    def suggestions(self, entry_id: int) -> list[dict]:
        e = self.get(entry_id)
        g = self.games.get(e.game_id) if e.game_id else None
        return [s.__dict__ for s in advisor.suggestions(e, self.prefix_dir(entry_id), g.extra if g else None)]

    def apply_suggestion(self, entry_id: int, key: str) -> LibraryEntry:
        match = next((s for s in self.suggestions(entry_id) if s["key"] == key), None)
        if match is None:
            raise LibraryError("That suggestion no longer applies.")
        if not match["changes"]:
            raise LibraryError("This suggestion is information only.")
        changes = dict(match["changes"])
        fix = changes.pop("enable_fix", None)
        if fix:
            self.enable_fix(entry_id, fix)
        script = changes.pop("set_executable", None)
        if script:
            self.set_executable(entry_id, script)
        return self.update(entry_id, **changes) if changes else self.get(entry_id)

    def _auto_onlinefix_overrides(self, e: LibraryEntry) -> None:
        """OnlineFix's fix is loaded through a proxy DLL (winmm.dll etc.) that Wine replaces with its own
        built-in unless overridden — without it the game fails Steam initialisation. Applied automatically
        (visible and editable in Properties → Compatibility) because the fix cannot work otherwise."""
        _OF_INI_CACHE.clear()                     # called after extracting / applying a fix: files changed
        if not (IS_LINUX and e.executable and launcher.is_windows_binary(Path(e.executable))):
            return
        missing, onlinefix, _ = advisor._missing_overrides(e)
        if onlinefix and missing and "game_dlls" not in e.compat_config.fixes:
            cfg = e.compat_config
            cfg.fixes = sorted(set(cfg.fixes) | {"game_dlls"})
            e.compat = cfg.to_dict()
            self.repo.update(e)
            log.info("%s: enabled the 'game DLLs' fix for OnlineFix (%s)", e.title, ", ".join(missing))

    def protonfix_status(self, entry_id: int, proton_name: str | None = None, app_id: int | None = None) -> str:
        e = self.get(entry_id)
        protons = self.protons()
        p = next((x for x in protons if x.name == proton_name), None) or self._proton_for(e)
        app_id = app_id if app_id is not None else e.steam_app_id
        if p is None:
            return "No Proton installed."
        if not p.has_protonfixes:
            return f"{p.name} does not include protonfixes (Valve builds rely on SteamAppId-based tweaks instead)."
        if not app_id:
            return f"{p.name} includes protonfixes, but without a Steam App ID only the default fixes apply."
        if p.has_fix_for(app_id):
            return f"{p.name} has a dedicated protonfix for Steam app {app_id}; it will be applied."
        return f"{p.name} has no specific fix for Steam app {app_id}; the default fixes apply."

    def prefix_info(self, entry_id: int) -> dict:
        d = self.prefix_dir(entry_id)
        return {"path": str(d), "exists": prefix_ready(d),
                "log": str(self.paths.logs / f"game-{entry_id}.log")}

    def prefix_tool(self, entry_id: int, tool: str) -> None:
        """Run winecfg or winetricks against the game's Proton prefix (user-initiated)."""
        e = self.get(entry_id)
        self.ensure_prefix_for(e)                    # install into the prefix this Proton really uses
        prefix = self.prefix_dir(entry_id)
        if not prefix_ready(prefix):
            raise LibraryError("The Proton prefix does not exist yet — launch the game once first.")
        proton = self._proton_for(e)
        if proton is None:
            raise LibraryError("No Proton installation was found.")
        try:
            env = winetricks_env(proton, prefix)
        except FileNotFoundError as exc:
            raise LibraryError(str(exc)) from exc
        if tool == "winecfg":
            argv = [env["WINE"], "winecfg"]
        elif tool == "winetricks":
            wt = shutil.which("winetricks")
            if not wt:
                raise LibraryError("winetricks is not installed.")
            argv = [wt]
        else:
            raise LibraryError(f"unknown tool {tool}")
        self._spawn(launcher.LaunchPlan(argv, str(prefix), env, tool), self.paths.logs / f"game-{entry_id}.log")

    # ---------------------------------------------------- debugging assistant
    @property
    def learned_path(self) -> Path:
        return self.paths.data / "learned_fixes.json"

    def steam_reference(self, e: LibraryEntry, game=None) -> dict | None:
        """How Steam itself runs this game, when Steam has (ezgd.library.steamref)."""
        from ezgd.library import steamref
        if not IS_LINUX:
            return None
        app = e.steam_app_id or ((game.extra or {}).get("steam_base_appid") if game else None)
        try:
            return steamref.reference(self.steam_root(), int(app) if app else None, self.protons())
        except Exception as exc:
            log.info("Steam reference for %s failed: %s", e.title, exc)
            return None

    def diagnose(self, entry_id: int, protondb: dict | None = None, with_system: bool = True,
                 symptom: str = "", integrity: dict | None = None, install_dest: str | None = None,
                 community: dict | None = None, evidence: dict | None = None) -> dict:
        from ezgd.library.diagnose import diagnose
        from ezgd.platform import syscheck
        e = self.get(entry_id)
        game = self.games.get(e.game_id) if e.game_id else None
        proton = self._proton_for(e)
        exe_dir = Path(e.executable).parent if e.executable else Path(e.install_path or ".")
        system = syscheck.collect(exe_dir, self.prefix_dir(e.id)) if with_system and IS_LINUX else None
        return diagnose(e, self.prefix_dir(e.id), self.paths.logs / f"game-{e.id}.log", protons=self.protons(),
                        proton_name=proton.name if proton else "", game_extra=game.extra if game else {},
                        system=system, protondb=protondb, symptom=symptom,
                        learned=fixgen.load_learned(self.learned_path), integrity=integrity,
                        methods=[m.to_dict() for m in (game.download_methods or [])] if game else [],
                        install_dest=Path(install_dest) if install_dest else None, community=community,
                        steam_ref=self.steam_reference(e, game), evidence=evidence,
                        play_crashes=crashes.records(self.paths.data, e.id)[:5],
                        measured=self.play_measurement(e.id)).to_dict()

    # --------------------------------------------------------------- trials
    TRIAL_SECONDS = 45
    MAX_TRIALS = 6

    MAX_DEEP_TRIALS = 18

    def trial_candidates(self, entry_id: int, findings: list[dict], generated: list[dict] | None = None,
                         deep: bool = False, protons: bool = True, *, all_candidates=False) -> list[dict]:
        """What "Try fixes for me" will test: the current setup, the recommended fixes, other Proton versions.
        ``deep`` ("Try everything"): every generic fix too, up to MAX_DEEP_TRIALS setups."""
        e = self.get(entry_id)
        current = (self._proton_for(e).name if self._proton_for(e) else "")
        cands = [{"label": f"Current setup ({current or 'Proton'})", "overrides": {}}]
        cfg = e.compat_config.to_dict()

        def with_option(opt: str) -> dict:
            c = dict(cfg)
            c["options"] = sorted(set(c.get("options") or []) | {opt})
            return {"compat": c}
        for f in findings:
            fx = f.get("fix") or {}
            if fx.get("kind") == "enable_fix" and fx["value"].startswith("opt:"):
                cands.append({"label": fx["label"], "overrides": with_option(fx["value"][4:])})
            elif fx.get("kind") == "enable_fix":
                c = dict(cfg)
                c["fixes"] = sorted(set(c.get("fixes") or []) | {fx["value"]})
                cands.append({"label": fx["label"] if fx["label"] != "Apply" else f["title"], "overrides": {"compat": c}})
            elif fx.get("kind") == "add_args":
                cands.append({"label": fx["label"], "overrides": {
                    "launch_args": advisor.with_game_args(e.launch_args or "", fx["value"])}})
            elif fx.get("kind") == "proton":
                cands.append({"label": fx["label"], "overrides": {"proton_version": fx["value"]}})
            elif fx.get("kind") == "winetricks" and f.get("confidence", 0) >= 0.5 and not \
                    any(v.startswith("dotnet") for v in fx["value"].split()):
                # proven in a test copy first (.NET installs take far too long for a test)
                cands.append({"label": fx["label"] + " (tested in a copy)",
                              "overrides": {"winetricks": fx["value"].split()}})
            elif fx.get("kind") == "restore_setup":   # what worked before is the best bet: tested first
                import json as _json
                spec = _json.loads(fx["value"] or "{}")
                ov = {k: v for k, v in spec.items() if k in ("proton_version", "launch_args", "compat", "executable")}
                if ov:
                    cands.insert(1, {"label": fx["label"], "overrides": ov})
        alternatives = self.protons() if protons else []
        if len(alternatives) > 1 and e.executable:
            from ezgd.library import diagnose, history, repair_state
            from ezgd.platform.pe import read_pe
            exe = Path(e.executable)
            info = read_pe(exe) if exe.is_file() and exe.suffix.lower() == ".exe" else None
            drivers = repair_state.system_changes(e)["drivers"]
            runs = history.runs(self.paths.logs / f"game-{entry_id}.log")
            scores = {}
            for run in runs:
                setup = run.setup or {}
                if run.diagnostic or setup.get("drivers") != drivers or setup.get("executable") != e.executable:
                    continue
                key = setup.get("proton")
                if run.worked or run.failed:
                    scores[key] = 1 if run.worked and run.exit_code == 0 else -1
            def score(p):
                dlls = diagnose.proton_dlls(getattr(p, "path", None), info.bits) if info else set()
                return scores.get(p.name, 0), len(dlls.intersection(info.imports)) if info else 0
            alternatives = sorted(alternatives, key=score, reverse=True)
        for p in alternatives:     # (not when the evidence says the cause is elsewhere)
            if p.name != current and not any(c["overrides"].get("proton_version") == p.name for c in cands):
                cands.append({"label": f"Use {p.name}", "overrides": {"proton_version": p.name}})
        graphics = any(k in (f.get("key") or "") for f in findings for k in ("graphics", "vulkan", "dx12", "dump-"))
        if (graphics or deep) and "wined3d" not in (cfg.get("options") or []) and \
                not any("wined3d" in str(c["overrides"]) for c in cands):
            cands.append({"label": "Use WineD3D instead of DXVK", "overrides": with_option("wined3d")})
        # the assistant's own fixes (learned ones first, already sorted by the generator)
        gen = list(generated or [])
        for g in gen:
            cands.insert(1 if g.get("learned_from") else len(cands), {
                "label": g["label"] + (f" (worked for {g['learned_from']})" if g.get("learned_from") else ""),
                "overrides": g["overrides"], "gen_id": g["gen_id"], "generated": True,
                "effectiveness": g.get("effectiveness", 0),
                "why": (f"Based on outcomes in {g['verified_games']} game(s) with this failure."
                        if g.get("verified_games") else g.get("why", ""))})
        cands[1:] = sorted(cands[1:], key=lambda item: -item.get("effectiveness", 0))
        if getattr(self, "trial_symptom", "") in ("mods", "settings"):
            preferred = ("disable:", "mods:", "toggle:no-") if self.trial_symptom == "mods" else ("clean:",)
            cands[1:] = sorted(cands[1:], key=lambda c: not (c.get("gen_id") or "").startswith(preferred))
        seen, out = set(), []
        for c in cands:
            k = repr(sorted((k, repr(v)) for k, v in c["overrides"].items()))
            if k not in seen:
                seen.add(k)
                out.append(c)
        if deep:
            return out if all_candidates else out[:self.MAX_DEEP_TRIALS]
        return out[:self.MAX_TRIALS + (2 if gen else 0)]

    MAX_PAIRS = 6

    def combine_candidates(self, results: list[dict]) -> list[dict]:
        """Pairs of single setups that each failed, for games that need two things at once. The ones that got
        furthest (survived longest) are combined first; conflicting pairs are skipped."""
        singles = [r for r in results if r.get("overrides") and not r.get("combined")
                   and (r.get("outcome") in ("crashed", "exited", "symptom") or r.get("stuck"))]
        singles.sort(key=lambda r: (-len(r.get("progress") or []), -(r.get("seconds") or 0)))
        top = []
        for run in singles:
            if run["overrides"] not in [item["overrides"] for item in top]:
                top.append(run)
            if len(top) == 5:
                break
        tried = [r.get("overrides") for r in results]
        pairs = []
        # Prefer pairs with strong evidence from both trials. Avoid retesting an equivalent setup.
        for score in range(1, 2 * len(top)):
            for i, left in enumerate(top):
                j = score - i
                if not i < j < len(top):
                    continue
                right = top[j]
                merged = merge_overrides(left["overrides"], right["overrides"])
                if not merged or merged in tried:
                    continue
                tried.append(merged)
                pairs.append({"label": f"{left['label']} + {right['label']}", "overrides": merged,
                              "combined": True})
                if len(pairs) >= self.MAX_PAIRS:
                    return pairs
        return pairs

    def _trial_prefix(self, entry_id: int, n: int, proton_name: str | None = None, *, source=None) -> tuple[Path, str]:
        """A throw-away copy of the game's prefix (instant reflink copy where the filesystem supports it) — or of
        the prefix of the tested Proton's kind; a fresh one when that Proton cannot use either."""
        src = source or self.prefix_source_for(entry_id, proton_name)
        dst = self.paths.prefixes / f"trial-{entry_id}-{n}"
        if dst.exists():
            shutil.rmtree(dst, ignore_errors=True)
        how = "a copy of the game's prefix"
        exe = self.get(entry_id).executable
        if not exe or not launcher.is_windows_binary(Path(exe)):
            dst.mkdir(parents=True)                    # a Linux game: no Wine, nothing to copy or prepare
            return dst, "no prefix (a Linux game)"
        if src is None or not prefix_ready(src):
            # another kind of Proton: a prefix of its own, prepared once with the runtimes the game's real prefix
            # has (a fresh one lacked e.g. the Visual C++ runtime, and every test of another Proton failed on that
            # instead of telling anything about Proton — Valor Mortis, 2026-10-14)
            src = self._trial_base(entry_id, proton_name)
            how = "a prefix of that Proton's kind (with the game's runtimes)"
        if src is not None and prefix_ready(src):
            # On non-CoW filesystems make a real copy. Never substitute a clean prefix when copying fails.
            try:
                r = subprocess.run(["cp", "-a", "--reflink=auto", str(src), str(dst)],
                                   capture_output=True, timeout=120)
                if r.returncode == 0 and prefix_ready(dst):
                    return dst, how
            except (OSError, subprocess.TimeoutExpired):
                log.warning("Could not copy trial prefix for %s", entry_id)
            shutil.rmtree(dst, ignore_errors=True)
            raise LibraryError("Could not copy the Proton prefix. Check available space and permissions.")
        dst.mkdir(parents=True)
        return dst, "a fresh prefix (no compatible prefix was available)"

    # runtimes worth carrying into a test prefix of another Proton (quick to install; .NET is not)
    CARRY_VERBS = ("directplay", "directmusic", "quartz", "devenum", "openal", "vcrun", "d3dx", "d3dcompiler", "xact", "xinput", "physx", "msxml", "vb6run", "xna", "faudio")

    def _trial_base(self, entry_id: int, proton_name: str | None) -> Path | None:
        """A prepared prefix for testing ``proton_name`` (kept and reused: tests copy it in an instant)."""
        e = self.get(entry_id)
        proton = self._proton_named(e, proton_name)
        if proton is None:
            return None
        base = self.paths.prefixes / f"testbase-{entry_id}-{safe_dirname(proton.name)}"
        if prefix_ready(base):
            return base
        if not self.init_prefix(entry_id, base, proton.name):
            return None
        from ezgd.library.diagnose import installed_verbs
        carry = sorted(v for v in installed_verbs(self.prefix_dir(entry_id)) if v.startswith(self.CARRY_VERBS))
        if carry:
            log_path = self.paths.logs / f"trial-{entry_id}.log"
            if self._winetricks_into(entry_id, carry, base, log_path, proton.name) != 0:
                shutil.rmtree(base, ignore_errors=True)
                raise LibraryError("Could not prepare the trial prefix with the game's components.")
        return base

    def init_prefix(self, entry_id: int, prefix: Path, proton_name: str | None = None) -> bool:
        """Have Proton create ``prefix`` the way it would for the game — by running Wine's own cmd.exe once (so
        winetricks can install into a prefix before the game was ever started with that Proton)."""
        if prefix_ready(prefix):
            return True
        e = self.get(entry_id)
        proton = self._proton_named(e, proton_name)
        if proton is None:
            return False
        cmd = next((p for p in (proton.path / "files" / "lib" / "wine" / "x86_64-windows" / "cmd.exe",
                                proton.path / "files" / "lib64" / "wine" / "x86_64-windows" / "cmd.exe") if p.is_file()),
                   None)
        if cmd is None:
            return False
        prefix.mkdir(parents=True, exist_ok=True)
        try:
            # Prefix preparation must run Proton's own cmd, even for games configured as Steam shortcuts.
            plan = self.launch_plan(entry_id, {"prefix_dir": str(prefix), "proton_version": proton.name,
                                               "launch_method": LaunchMethod.PROTON,
                                               "executable": str(cmd), "launch_args": "/c exit 0"})
        except (LibraryError, launcher.LaunchError, OSError):
            return False
        plan.env = {**plan.env, "WINEDEBUG": "-all"}
        log_path = self.paths.logs / f"trial-{entry_id}.log"
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} preparing a prefix for {proton.name}\n")
        proc = self._spawn(plan, log_path)
        try:
            proc.wait(timeout=240)
        except subprocess.TimeoutExpired:
            launcher.terminate(proc)
        _stop_prefix_processes(prefix)
        return prefix_ready(prefix)

    def run_trial(self, entry_id: int, cand: dict, n: int, cancel: threading.Event | None = None, *,
                  seconds: int | None = None, deep: bool = False, hidden: bool | None = None,
                  early: bool = False, trial_entry=None) -> dict:
        """Launch the game once with ``cand`` in a test prefix; report whether it crashed, exited or kept running.
        ``seconds``: how long it may run (a slow first start gets more); ``deep``: record registry lookups too;
        ``hidden``: off-screen and muted, its pictures judged (default: the setting, where the desktop allows it);
        ``early``: sample more often during short checks. Every trial stops at a detected menu."""
        r = self._run_trial_once(entry_id, cand, n, cancel, seconds=seconds, deep=deep, hidden=hidden, early=early,
                                 trial_entry=trial_entry)
        if r.get("meter_crash") and not (cancel is not None and cancel.is_set()):
            # MangoHud itself crashed in the game: never blame the setup for that — the game is tested again without
            # it, and so are its next tests
            log.info("MangoHud crashed in a test of entry %s: tested again without it", entry_id)
            self._no_meter.add(entry_id)
            r = self._run_trial_once(entry_id, cand, n, cancel, seconds=seconds, deep=deep, hidden=hidden,
                                     early=early, trial_entry=trial_entry)
        return r

    def _run_trial_once(self, entry_id: int, cand: dict, n: int, cancel: threading.Event | None, *,
                        seconds: int | None, deep: bool, hidden: bool | None, early: bool, trial_entry=None) -> dict:
        if self.is_running(entry_id):
            raise LibraryError("Stop the game first.")
        try:
            seed = getattr(trial_entry, "_recovery_prefix", None)
            kwargs = {"source": seed} if seed else {}
            prefix, how = self._trial_prefix(entry_id, n, cand["overrides"].get("proton_version"), **kwargs)
            if seed:
                how = "rebuilt prefix with migrated game data"
        except LibraryError as exc:
            return dict(cand, outcome="error", seconds=0, detail=str(exc), comparable=False)
        log_path = self.paths.logs / f"trial-{entry_id}.log"
        started = time.monotonic()
        result = {"label": cand["label"], "overrides": cand["overrides"], "prefix": how}
        result["comparable"] = not (how.startswith("a fresh prefix") and prefix_ready(self.prefix_dir(entry_id)))
        edited = []
        try:
            if cancel is not None and cancel.is_set():
                return dict(result, outcome="cancelled", detail="Stopped", seconds=0)
            if getattr(trial_entry, "_first_launch", False) and not prefix_ready(prefix):
                if not self.init_prefix(entry_id, prefix, cand["overrides"].get("proton_version")):
                    return dict(result, outcome="error", seconds=0, detail="Could not initialize the test prefix.")
            if getattr(trial_entry, "_profile_dirs", None):
                from ezgd.library import environment_repair
                environment_repair.directories(prefix, trial_entry._profile_dirs)
            if trial_entry:
                from ezgd.library import investigation
                delta = investigation.runtime_delta(self.prefix_dir(entry_id), prefix)
            edits = cand["overrides"].get("edits") or []
            if edits:                                  # config edits: on the trial copy, or undone right after
                if trial_entry:
                    from ezgd.library import advanced
                    edits = advanced.remap(edits, self.get(entry_id), trial_entry,
                                           self.prefix_dir(entry_id), prefix)
                edited = fixgen.apply_edits(edits, (self.prefix_dir(entry_id), prefix))
            verbs = cand["overrides"].get("winetricks") or []
            if verbs:                                  # components / Windows version: into the copy, then test
                if not prefix_ready(prefix):
                    self.init_prefix(entry_id, prefix, cand["overrides"].get("proton_version"))
                if not prefix_ready(prefix):
                    result.update(outcome="error", seconds=0, detail="needs the game's own prefix — start the game "
                                                                     "once first")
                    return result
                code = self._winetricks_into(entry_id, verbs, prefix, log_path, cand["overrides"].get("proton_version"))
                if code != 0:
                    result.update(outcome="error", seconds=0, detail=f"installing {' '.join(verbs)} into the test copy "
                                  f"failed: {self._winetricks_failure(entry_id, ' '.join(verbs), log_path)}")
                    return result
            if cancel is not None and cancel.is_set():
                return dict(result, outcome="cancelled", detail="Stopped", seconds=0)
            regs = cand["overrides"].get("registry") or []
            if regs:                                   # the release's .reg files: into the copy, then test
                if not prefix_ready(prefix):
                    self.init_prefix(entry_id, prefix, cand["overrides"].get("proton_version"))
                self.import_reg(entry_id, prefix, regs, cand["overrides"].get("proton_version"))
            if deep:
                self._trace_calls_in(entry_id, prefix, cand["overrides"].get("proton_version"))
            opts = {"trial_entry": trial_entry} if trial_entry else {}
            launch = {**cand["overrides"], "prefix_dir": str(prefix)}
            if trial_entry and launch.get("executable"):
                from ezgd.library import advanced
                launch["executable"] = str(advanced.redirect(Path(launch["executable"]),
                                           Path(self.get(entry_id).install_path), Path(trial_entry.install_path)))
            plan = self.launch_plan(entry_id, launch, **opts)
            plan.env = {**plan.env, **self.GRAPHICS_LOG_ENV,
                        "WINEDEBUG": self.DIAGNOSTIC_WINEDEBUG + (self.DEEP_WINEDEBUG if deep else "")}
            if getattr(trial_entry, "_loader_focus", ""):
                plan.env["WINEDEBUG"] += ",trace+module"
            if trial_entry:
                from ezgd.library import proton_checks
                graphics = Path(trial_entry.install_path).parent / f"graphics-{time.time_ns()}"
                graphics.mkdir(mode=0o700)
                plan.env.update(proton_checks.logging_env(graphics))
                plan.env["PYTHONDONTWRITEBYTECODE"] = "1"
            limit = seconds or self.TRIAL_SECONDS
            if self.trial_watch and not early:         # it quits at random, later than a test: watched that long
                limit = max(limit, self.trial_watch)   # (a test still ends as soon as the game fails)
            symptom = self.trial_symptom if self.trial_symptom in probes.PROBED else ""
            measure_dir = None
            if symptom == "slow" and IS_LINUX and shutil.which("mangohud") and limit >= 25:
                # frame times of the run (MangoHud's log), to compare with the current setup's
                measure_dir = self.paths.data / "measure" / f"trial-{entry_id}-{n}"
                shutil.rmtree(measure_dir, ignore_errors=True)
                conf = probes.logging_conf(measure_dir.with_suffix(".conf"), measure_dir, 8, max(5, limit - 16))
                plan.env = {**plan.env, "MANGOHUD": "1", "MANGOHUD_CONFIGFILE": str(conf)}
            # the frame meter (ezgd.library.probes): did it present frames, from when, did they stop? — screenshots
            # can be black while a game draws. (When measuring speed, that log is the meter: it starts at 8 s and
            # ends 8 s before the test does, so a stop at its end is no freeze.)
            meter_dir, meter_end = measure_dir, 8 + max(5, limit - 16) + probes.FRAME_START
            if meter_dir is None and IS_LINUX and entry_id not in self._no_meter and shutil.which("mangohud"):
                meter_dir, meter_end = self.paths.data / "measure" / f"frames-{entry_id}-{n}", None
                shutil.rmtree(meter_dir, ignore_errors=True)
                conf = probes.frames_conf(meter_dir.with_suffix(".conf"), meter_dir, limit + 60)
                plan.env = {**plan.env, "MANGOHUD": "1", "MANGOHUD_CONFIGFILE": str(conf)}
            if entry_id in self._no_meter:            # MangoHud crashed in this game: its tests run without it at all
                plan.env = {k: v for k, v in plan.env.items() if k not in ("MANGOHUD", "MANGOHUD_CONFIGFILE")}
                meter_dir = measure_dir = None
            had_mangohud = plan.env.get("MANGOHUD") == "1"
            # (WineD3D draws with OpenGL: MangoHud's Vulkan layer sees none of its frames)
            wined3d = plan.env.get("PROTON_USE_WINED3D") == "1" or "PROTON_USE_WINED3D=1" in (plan.shell_script or "")
            run_log = self.paths.logs / f"trial-{entry_id}-deep.log" if deep else log_path
            use_hidden = bool(hidden if hidden is not None else self.settings.settings.hidden_tests) and IS_LINUX \
                and hidden_mod.available()
            pics: list = []
            last_img = None
            saw_window = False                         # KWin saw the game's own window (hidden tests)
            wall_start = time.time()                   # the window the system log is read for (ezgd.library.syslog)
            run_pids: set[int] = set()
            probe = probes.Probe(symptom, hidden=use_hidden) if symptom in ("no_sound", "controller", "online") \
                else None
            # a game that draws only when something changes is asked to draw: else it looks frozen
            watch = None
            for attempt in (1, 2):
                if cancel is not None and cancel.is_set():
                    return dict(result, outcome="cancelled", detail="Stopped", seconds=0)
                meter_start = time.time()              # (the frames of this attempt only)
                if attempt == 2 and meter_dir is not None and meter_dir is not measure_dir:
                    shutil.rmtree(meter_dir, ignore_errors=True)
                if deep:
                    run_log.write_text("")
                with open(run_log, "a", encoding="utf-8") as fh:
                    fh.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} trial {n}: {cand['label']} · diagnostic run"
                             + (" · looking closer" if deep else "") + "\n")
                    offset = fh.tell()
                hs = hidden_mod.HiddenSession([Path(self.get(entry_id).executable or "x").name.lower()]) \
                    if use_hidden else None
                if hs is not None and not hs.start():
                    hs = None
                if time.monotonic() >= getattr(trial_entry, "_trial_deadline", float("inf")):
                    if hs is not None:
                        hs.stop()
                    return dict(result, outcome="error", seconds=0, detail="Super Deep time limit reached.")
                try:
                    proc = self._spawn(plan, run_log)
                except Exception:
                    if hs is not None:
                        hs.stop()
                    raise
                started = time.monotonic()  # exclude runtime installs and prefix setup
                code = None
                run_pids.add(proc.pid)
                if meter_dir is not None and meter_dir is not measure_dir:
                    watch = repaint.QuietWatch(meter_dir, self.REPAINT_FROM, self.REPAINT_EVERY, self.REPAINT_QUIET,
                                               limit + 60)
                box = _BoxWatch(run_log, offset)
                if early and limit <= 30:              # a quick check: a look every few seconds
                    looks = [t for t in (6, 11, 16, 21) if t < limit - 1] + [limit - 2]
                else:
                    looks = list(self.SCREEN_LOOKS)
                    if looks and limit > 50:
                        looks.extend(range(50, limit, 10))
                on_screen = False
                visible_menu = False
                loading_checks = 0
                wins: list = []
                checked = 0.0
                children = {}
                while time.monotonic() - started < limit:
                    if time.monotonic() >= getattr(trial_entry, "_trial_deadline", float("inf")):
                        break
                    if cancel is not None and cancel.is_set():
                        break
                    code = proc.poll()
                    if code is not None:
                        children = (_trial_children(proc, prefix, Path(trial_entry.install_path))
                                    if trial_entry else {})
                        if not children:
                            break
                        run_pids.update(children)
                        result["handoff"] = sorted(set(result.get("handoff", ())) | set(children.values()))[:24]
                        code = None
                    if box.seen():                         # the game stopped on an error pop-up: read, close, done
                        break
                    if time.monotonic() - checked >= (1.0 if hs is not None else 2.0):
                        checked = time.monotonic()
                        ours = self._trial_pids(proc, prefix) | set(children)
                        run_pids |= ours                   # (the kernel names the processes it kills by pid)
                        if probe is not None:              # the reported problem, watched while it runs
                            probe.sample(ours)
                        if hs is not None:                 # the test's windows kept away, its sound muted
                            wins = hs.check(ours)
                            hs.mute(ours)
                            saw_window = saw_window or any(w["class"].startswith("steam_app_") for w in wins)
                        if watch is not None:
                            watch.pids = ours
                    if looks and time.monotonic() - started >= looks[0]:
                        at = int(time.monotonic() - started)
                        looks.pop(0)                       # errors Wine does not know: read the game's screen
                        if hs is not None:
                            win = next((w for w in wins if w["away"] and w["class"].startswith("steam_app_")),
                                       next((w for w in wins if w["away"]), None))
                            img = hidden_mod.capture(win["id"]) if win else None
                            if img is not None:
                                look = picture.analyze(img, at)
                                pics.append(look)
                                if not look.black:
                                    last_img = img
                                if look.errors:
                                    with open(log_path, "a", encoding="utf-8") as fh:
                                        fh.write("".join(screenread.PREFIX + ln + "\n" for ln in look.errors))
                                    on_screen = True
                                    break
                                if look.menu:
                                    break
                        else:
                            lines = screenread.look(log_path)
                            if screenread.stopped_on_error(lines):
                                on_screen = True
                                break
                            if "ezgd-menu" in lines:
                                visible_menu = True
                                break
                            loading_checks = loading_checks + 1 if "ezgd-loading" in lines else 0
                    time.sleep(0.5)
                if watch is not None:
                    watch.close()
                if hs is not None:
                    hs.stop()
                if box.notice and not box.found and attempt == 1 and not (cancel is not None and cancel.is_set()):
                    # a one-time notice held the game (OnlineFix's greeting: "You will get this message only once")
                    # — not an error: once it has been shown, the game starts without it. Test once more.
                    launcher.terminate(proc)
                    _stop_prefix_processes(prefix)
                    with open(log_path, "a", encoding="utf-8") as fh:
                        fh.write("=== a notice (not an error) held the game — testing again\n")
                    started = time.monotonic()
                    continue
                break
            secs = int(time.monotonic() - started)
            shown, shown_why = picture.judge(pics) if pics else ("unknown", "")
            if visible_menu:
                shown, shown_why = "menu", "main menu detected"
            elif loading_checks >= 3:
                shown, shown_why = "loading", "still on a loading screen across three checks"
            if last_img is not None:
                result["picture_file"] = picture.thumbnail(
                    last_img, self.paths.data / "investigations" / f"trial-{entry_id}-{n}.jpg")
            result["picture"] = shown
            if trial_entry and proc.poll() is not None:
                children = _trial_children(proc, prefix, Path(trial_entry.install_path))
            still = (proc.poll() is None or bool(children)) and not box.found and not on_screen
            if (trial_entry and still and shown in ("frozen", "loading", "black")
                    and secs >= 15 and not (cancel and cancel.is_set())):
                from ezgd.library import crashes
                try:
                    sample = crashes.snapshot([proc.pid, *list(children)[:7]], interval=.25)
                    result["thread_state"] = sample.get("verdict") if sample.get("threads") else None
                except (OSError, ValueError):
                    pass  # Process exited during sampling.
            if proc.poll() is None:
                launcher.terminate(proc)
            elif children:
                import signal
                for pid in children:
                    try:
                        if os.getsid(pid) == proc.pid:
                            os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
            text = _read_run(run_log, offset, condense=deep)
            if deep:                                   # which of the files it asked for were not there
                text = _mark_missing_files(text, prefix)
                with open(log_path, "a", encoding="utf-8") as fh:        # the condensed run into the trial log
                    fh.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} trial {n}: {cand['label']} · diagnostic run"
                             " · looking closer (condensed)\n" + text)
                run_log.unlink(missing_ok=True)
            seen = probe.result(text) if probe is not None else None
            perf = None
            if measure_dir is not None:
                found = probes.newest_log(measure_dir, wall_start)
                perf = probes.read_log(found) if found else None
            for line in ([probes.marker(seen)] if seen else []) + ([probes.perf_marker(perf)] if perf else []):
                text += "\n" + line.rstrip("\n")
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(line)
            sys_events, sys_text = self._system_log(entry_id, wall_start, run_pids,
                                                    cand["overrides"].get("executable"))
            if sys_text:                               # the kernel / graphics driver's view, as markers
                text += "\n" + sys_text
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(sys_text)
            meter = probes.read_frames(meter_dir, meter_start) if meter_dir is not None else None
            if meter_dir is not None and meter_dir is not measure_dir:
                shutil.rmtree(meter_dir, ignore_errors=True)
            if meter is not None:
                text += "\n" + probes.frames_marker(meter).rstrip("\n")
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(probes.frames_marker(meter))
            if had_mangohud and not still and any(
                    ev.kind in ("segfault", "core") and "mangohud" in (ev.lib + ev.detail).lower() for ev in sys_events):
                result["meter_crash"] = True
            reason = _trial_reason(text) or next((ev.describe() for ev in sys_events if ev.ours), "")
            frames = _drew_frames(text)
            vulkan = not wined3d and bool(re.search(
                r'(DXVK: v\d|vkd3d-proton|Loaded L"[^"]*[\\/](d3d9|d3d11|d3d12|d3d12core|dxgi|vulkan-1|winevulkan)\.dll")',
                text, re.I))
            fv = probes.frame_verdict(meter, min(secs, meter_end) if meter_end else secs, still, vulkan)
            shown, shown_why, frames = _with_meter(fv, shown, shown_why, frames,
                                                   watch is not None and watch.alive)
            if shown == "unknown":                 # (its threads were read because it looked frozen or black)
                result.pop("thread_state", None)
            result["picture"] = shown
            if meter is not None:
                result["meter"] = {**meter, "stalled": fv["stalled"]}
            # how far it got: Wine's log plus the engine's own log (written inside the test prefix, or in the
            # game folder during this test)
            from ezgd.library import diagnose as _dg
            from ezgd.library import history as _hist
            eng = ""
            # A previous script traceback must not count as a reproduced failure.
            since = wall_start if self.script_trial == entry_id else time.time() - secs - 5
            try:
                exe = Path(launch.get("executable") or (trial_entry or self.get(entry_id)).executable or "")
                name, eng = _dg.engine_logs(exe, prefix, _dg.engine_of(exe))
                if name and Path(name).stat().st_mtime < since:
                    eng = ""                              # older than this test
            except Exception:
                eng = ""
            try:                                      # what the game itself logged (any engine), and mod loaders
                eng += "\n" + run_logs(exe, prefix, since)
            except Exception:
                pass
            if shown == "menu":                        # its picture showed a menu: it got into the game
                eng += "\nezgd-picture: Main menu shown"
            if saw_window:
                eng += "\nezgd-window: game window opened"
            if shown in ("menu", "moving") or perf is not None or (fv["drawing"] and not fv["stalled"]):
                eng += "\nezgd-frames: drawing frames"
            progress = _hist.phase(text + "\n" + eng).reached
            if shown in ("menu", "moving"):
                frames = True
            elif shown == "black" and frames is None:
                frames = False
            from ezgd.library.repairs import startup
            result["startup"] = startup(shown, progress, frames)
            result["progress"] = progress
            # the test's detailed Wine log is evidence the assistant analyses next (investigate / adaptive trials)
            keep = text if len(text) < 1536 * 1024 else (
                text[:512 * 1024] + "\n…\n" + _essentials(text[512 * 1024:-1024 * 1024]) + "\n…\n"
                + text[-1024 * 1024:])
            ev = self.trial_evidence.setdefault(entry_id, {})
            ev[n] = {"text": keep, "exit_code": None if still else code, "seconds": secs, "label": cand["label"],
                     "overrides": cand["overrides"], "extra": eng[-200_000:], "started": wall_start}
            if trial_entry:
                from ezgd.library import trial_lab
                ev[n]["graphics"] = proton_checks.graphics_logs(graphics)
                ev[n]["runtime_delta"] = delta
                focus = getattr(trial_entry, "_loader_focus", "")
                if focus:
                    ev[n]["lookups"] = proton_checks.loader_trace(text, [focus])
                dumps = trial_lab.dumps(trial_entry, prefix, wall_start)
                ev[n]["timeline"] = trial_lab.timeline(ev[n], dumps)
                ev[n]["faults"] = trial_lab.faults(dumps)
                ev[n]["crash_clues"] = investigation.crash_clues(ev[n], result.get("handoff", []))
            for old_n in sorted(ev)[:-8]:              # loader errors are early, crashes late: head + tail kept
                del ev[old_n]
            result["frames"] = frames
            if sys_events:
                result["system"] = [ev.describe() for ev in sys_events]
            if cancel is not None and cancel.is_set() and still:
                result.update(outcome="cancelled", seconds=secs, detail="stopped by you")
            elif still:
                stuck = result["startup"] == "unconfirmed" or bool(box.notice)
                result.update(outcome="ran", seconds=secs, stuck=stuck,
                              detail=f"kept running for {secs}s without crashing"
                              + (f" — {shown_why}" if shown in ("menu", "black", "frozen", "loading") else
                                 {True: f" — {fv['text']}" if fv["text"] else ", drawing frames",
                                  False: ", but drew no frames (black screen?)", None: ""}[frames])
                              + ("" if shown == "menu" else " — got to the game" if "game loaded" in progress else
                                 " — but it waits on a notice (press OK when you play)" if box.notice else
                                 " — but no sign it got past start-up" if stuck and progress else "")
                              + (f" ({reason})" if reason else ""))
            elif reason:
                result.update(outcome="crashed", seconds=secs, detail=f"stopped after {secs}s: {reason}"
                              + (f" (got to: {progress[-1]})" if progress else ""))
            else:
                result.update(outcome="exited", seconds=secs, detail=f"exited with code {code} after {secs}s"
                              + (f" (got to: {progress[-1]})" if progress else ""))
            result["exit_code"] = code
            if symptom:
                self._judge_symptom(entry_id, result, cand, symptom, seen, perf)
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(f"=== trial result: {result['outcome']} — {result['detail']}\n")
        except OSError as exc:
            result.update(outcome="error", seconds=0, detail=str(exc), comparable=False)
        except (LibraryError, launcher.LaunchError) as exc:
            result.update(outcome="error", seconds=0, detail=str(exc))
        finally:
            fixgen.revert_edits(edited)
            _stop_prefix_processes(prefix)
            for _ in range(5):                       # wineserver may still flush the registry on its way out
                shutil.rmtree(prefix, ignore_errors=True)
                if not prefix.exists():
                    break
                time.sleep(1)
        return result

    # folders inside a prefix where Windows games keep saves and settings
    SAVE_DIRS = ("AppData/Roaming", "AppData/Local", "AppData/LocalLow", "Documents", "Saved Games")

    # ---------------------------------------------- one prefix per kind of Proton
    def _proton_named(self, e: LibraryEntry, name: str | None = None):
        if name:
            p = next((x for x in self.protons() if x.name == name), None)
            if p is not None:
                return p
        return self._proton_for(e)

    def ensure_prefix_for(self, e: LibraryEntry, proton_name: str | None = None) -> str | None:
        """Before Proton runs: make the game's prefix one this Proton can use (see ezgd.platform.prefixguard). A
        prefix made by another kind of Proton (or a newer build) is put aside as that kind's prefix, this kind's own
        prefix comes back (or a new one is made), and saves move along. Returns a message when it switched."""
        from ezgd.platform import prefixguard as pg
        if not IS_LINUX or not e.executable or not launcher.is_windows_binary(Path(e.executable)):
            return None
        proton = self._proton_named(e, proton_name)
        want = pg.proton_prefix_version(getattr(proton, "path", None))
        cur = self.prefix_dir(e.id)
        if not want:
            return None
        if not cur.exists():
            pg.mark(cur, want)                             # a new prefix: remember who makes it
            return None
        have, damaged = pg.effective_version(cur, self._log_tail(e.id))
        if pg.compatible(have, want) and not damaged:
            if pg.family(have) == pg.family(want) or not have:
                pg.mark(cur, want)                         # (an upgrade within the same kind is Proton's job)
            return None
        if self.is_running(e.id):
            return None
        old_fam, new_fam = pg.family(have) or "unknown", pg.family(want) or "unknown"
        stamp = time.strftime('%Y%m%d-%H%M%S')
        # a prefix a failed upgrade mixed up is kept only as a backup (".old-…"), never used again
        retired = cur.with_name(f"{cur.name}.old-{stamp}" if damaged else pg.slot_name(cur.name, old_fam))
        if retired.exists():                               # an older copy of that kind: keep it, out of the way
            retired.rename(retired.with_name(f"{retired.name}.old-{stamp}"))
        cur.rename(retired)
        back = cur.with_name(pg.slot_name(cur.name, new_fam))
        reused = back.exists() and pg.compatible(pg.effective_version(back)[0], want)
        if reused:
            back.rename(cur)
        else:
            pg.mark(cur, want)
        moved = self._carry_saves(retired, cur)
        msg = (f"{e.title}: {proton.name if proton else 'this Proton'} cannot use the game's prefix (made by "
               f"{have}) — it now uses {'its own earlier' if reused else 'a new'} prefix"
               + (f", with your saves copied over ({moved} files)" if moved else "")
               + ". The other prefix is kept for when you switch back.")
        log.info(msg)
        try:
            with open(self.paths.logs / f"game-{e.id}.log", "a", encoding="utf-8") as fh:
                fh.write(f"\n=== prefix switched: {have} → {want} ({'reused' if reused else 'new'}; "
                         f"{retired.name} kept; {moved} save files copied)\n")
        except OSError:
            pass
        return msg

    def _log_tail(self, entry_id: int, limit: int = 2 * 1024 * 1024) -> str:
        p = self.paths.logs / f"game-{entry_id}.log"
        try:
            size = p.stat().st_size
            with open(p, "rb") as fh:
                fh.seek(max(0, size - limit))
                return fh.read().decode("utf-8", "replace")
        except OSError:
            return ""

    def _carry_saves(self, src_prefix: Path, dst_prefix: Path) -> int:
        """Saves and settings (AppData, Documents …) from one prefix into another: missing or older files are
        replaced by the newer ones, so progress follows the player between Proton versions."""
        src_user = src_prefix / "pfx" / "drive_c" / "users" / "steamuser"
        dst_user = dst_prefix / "pfx" / "drive_c" / "users" / "steamuser"
        n = 0
        for rel in self.SAVE_DIRS:
            src = src_user / rel
            if not src.is_dir():
                continue
            for f in src.rglob("*"):
                if not f.is_file() or f.is_symlink():
                    continue
                if any(part in ("Temp", "Microsoft", "Packages", "CrashDumps") for part in f.relative_to(src).parts[:1]):
                    continue
                t = dst_user / rel / f.relative_to(src)
                try:
                    if t.exists() and t.stat().st_mtime >= f.stat().st_mtime:
                        continue
                    t.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(f, t)
                    n += 1
                except OSError:
                    continue
        return n

    def prefix_source_for(self, entry_id: int, proton_name: str | None) -> Path | None:
        """For a test run with ``proton_name``: the prefix to copy (the game's own, or that Proton kind's)."""
        from ezgd.platform import prefixguard as pg
        e = self.get(entry_id)
        cur = self.prefix_dir(entry_id)
        want = pg.proton_prefix_version(getattr(self._proton_named(e, proton_name), "path", None))
        have, damaged = pg.effective_version(cur, self._log_tail(entry_id))
        if not damaged and pg.compatible(have, want):
            return cur
        slot = cur.with_name(pg.slot_name(cur.name, pg.family(want) or "unknown"))
        return slot if slot.exists() and pg.compatible(pg.effective_version(slot)[0], want) else None

    def repair_prefix(self, entry_id: int) -> str:
        """Stage a healthy private prefix first. Never remove or edit the old one."""
        import tempfile
        current = self.prefix_dir(entry_id)
        if (self.is_running(entry_id) or current.is_symlink() or not current.is_dir()
                or current.resolve().parent != self.paths.prefixes.resolve()):
            raise LibraryError("A stopped game with its own local prefix is required.")
        root = current / "pfx" if (current / "pfx").is_dir() else current
        if all((root / key).is_file() and (root / key).stat().st_size for key in ("system.reg", "user.reg")):
            return "The prefix already fits this game."
        with tempfile.TemporaryDirectory(dir=current.parent, prefix=".repair-") as folder:
            fresh = Path(folder) / "prefix"
            if not self.init_prefix(entry_id, fresh):
                raise LibraryError("Could not initialize a replacement. Original prefix unchanged.")
            _stop_prefix_processes(fresh)
            new = fresh / "pfx" if (fresh / "pfx").is_dir() else fresh
            if not all((new / key).is_file() and (new / key).stat().st_size for key in ("system.reg", "user.reg")):
                raise LibraryError("Replacement registry incomplete. Original prefix unchanged.")
            for src, name, size, _ in saves.collect(current):
                dest = saves.users_dir(fresh) / name
                if (not src.is_file() or not src.resolve().is_relative_to(current.resolve())
                        or not dest.resolve().is_relative_to(fresh.resolve()) or dest.is_symlink()):
                    raise LibraryError("Save path is outside the private prefix.")
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
                if dest.stat().st_size != size:
                    raise LibraryError("Save migration failed. Original prefix unchanged.")
            old = Path(self.rebuild_prefix(entry_id))
            try:
                fresh.rename(current)
            except OSError:
                old.rename(current)
                raise
        return f"Rebuilt the damaged prefix with saves and settings. Previous prefix kept as {old.name}."

    def rebuild_prefix(self, entry_id: int) -> str:
        """Move the prefix aside (kept as ``game-N.old-<time>``) so Proton creates a fresh one on the next Play."""
        if self.is_running(entry_id):
            raise LibraryError("Stop the game first.")
        d = self.prefix_dir(entry_id)
        if not d.exists():
            return ""
        self.backup_saves(entry_id, "before-reset", quiet=True)
        if not is_within(d, self.paths.prefixes) or d.resolve() == self.paths.prefixes.resolve():
            raise LibraryError("Refusing to touch a folder outside the app's prefixes.")
        old = d.with_name(f"{d.name}.old-{time.strftime('%Y%m%d-%H%M%S')}")
        d.rename(old)
        log.info("prefix of entry %s moved aside to %s", entry_id, old)
        return str(old)

    # ------------------------------------------------------------ save backups
    SYNC_SUBDIR = "EZ Game saves"

    def _sync_folder(self, e: LibraryEntry) -> Path | None:
        """The game's backups in the synced folder (Settings → Advanced settings → Updates & saves), if one is set and reachable."""
        base = (getattr(self.settings.settings, "save_sync_dir", "") or "").strip()
        if not base or not Path(base).is_dir():         # not set, or the drive / share is not there right now
            return None
        return Path(base) / self.SYNC_SUBDIR / saves.key_for(e.title)

    def save_folder(self, e: LibraryEntry) -> Path:
        """Where new backups go: the synced folder when one is set (so every PC sees them), else the app's own."""
        sync = self._sync_folder(e)
        if sync is not None:
            try:
                sync.mkdir(parents=True, exist_ok=True)
                self._copy_local_backups(e, sync)
                return sync
            except OSError as exc:
                log.warning("synced save folder %s not usable: %s — backups stay on this PC", sync, exc)
        return self.paths.save_backups / saves.key_for(e.title)

    def _save_folders(self, e: LibraryEntry) -> list[Path]:
        local = self.paths.save_backups / saves.key_for(e.title)
        sync = self._sync_folder(e)
        return [p for p in (sync, local) if p is not None]

    def _copy_local_backups(self, e: LibraryEntry, sync: Path) -> None:
        """Backups made before the synced folder was chosen join it (copied — the local ones stay)."""
        local = self.paths.save_backups / saves.key_for(e.title)
        if not local.is_dir():
            return
        from ezgd.core import safefiles
        for z in local.glob("*.zip"):
            target = sync / z.name
            if not target.exists() and not target.is_symlink() and not z.is_symlink():
                safefiles.write_file(sync, z.name, z)    # (never through a link planted there)

    def backup_saves(self, entry_id: int, reason: str = "manual", quiet: bool = False,
                     max_bytes: int | None = None, protect: Path | None = None) -> dict | None:
        """Zip this game's saves (see ezgd.library.saves). Returns the backup, or None when there was nothing new.
        ``quiet``: a failure is logged instead of raised (automatic backups must never block anything)."""
        try:
            e = self.get(entry_id)
            pfx = self.prefix_dir(entry_id)
            if not saves.users_dir(pfx).is_dir():
                if quiet or reason == "before-update":
                    return None
                raise LibraryError("This game has no saves to back up yet: it has its own Proton prefix only after "
                                   "it was started once (Linux).")
            b = saves.backup(pfx, self.save_folder(e), title=e.title, reason=reason, entry_id=e.id,
                             max_bytes=max_bytes, force=reason == "manual",
                             keep=None if getattr(self.settings.settings, "keep_more_save_backups", False)
                             else saves.KEEP_FEW, protect=protect)
        except (saves.SaveBackupError, OSError) as exc:
            if quiet:
                log.warning("save backup of entry %s (%s) failed: %s", entry_id, reason, exc)
                return None
            raise LibraryError(str(exc)) from exc
        if b is not None:
            self.emit("saves_changed", entry_id)
        return b.public() if b is not None else None

    def save_backups(self, entry_id: int) -> dict:
        """This game's backups (also those from an earlier install of the same title) and what is in its prefix."""
        e = self.get(entry_id)
        pfx = self.prefix_dir(entry_id)
        files = saves.collect(pfx) if saves.users_dir(pfx).is_dir() else []
        folder = self.save_folder(e)
        seen: dict[str, dict] = {}
        for f in self._save_folders(e):                # the synced folder first: backups from every PC
            for b in saves.list_backups(f):
                seen.setdefault(b.path.name, {**b.public(), "synced": f != self.paths.save_backups /
                                              saves.key_for(e.title)})
        backups = sorted(seen.values(), key=lambda b: b["created"], reverse=True)
        return {"backups": backups, "synced": self._sync_folder(e) is not None,
                "folder": str(folder), "has_prefix": saves.users_dir(pfx).is_dir(),
                "current_files": len(files), "current_bytes": sum(f[2] for f in files),
                "current_folders": saves._folders(files), "supported": IS_LINUX}

    def _own_backup(self, e: LibraryEntry, path: str) -> Path:
        p = Path(path)
        if p.suffix != ".zip" or not p.is_file() or not any(is_within(p, f) for f in self._save_folders(e)):
            raise LibraryError("That is not a save backup of this game.")
        return p

    def restore_save_backup(self, entry_id: int, path: str) -> dict:
        """Put a backup's files back into the prefix; the current saves are backed up first (undo)."""
        e = self.get(entry_id)
        if self.is_running(entry_id):
            raise LibraryError("Quit the game first — it would overwrite the restored saves.")
        z = self._own_backup(e, path)
        safety = self.backup_saves(entry_id, "before-restore", quiet=True, protect=z)   # (z may be the oldest)
        try:
            n = saves.restore(z, self.prefix_dir(entry_id))
        except saves.SaveBackupError as exc:
            raise LibraryError(str(exc)) from exc
        self.emit("saves_changed", entry_id)
        return {"files": n, "safety": safety}

    def delete_save_backup(self, entry_id: int, path: str) -> None:
        e = self.get(entry_id)
        self._own_backup(e, path).unlink()
        self.emit("saves_changed", entry_id)

    def _auto_backup(self, entry_id: int, played: int) -> None:
        """After a play session: back the saves up in the background (never blocks the reaper)."""
        if played < 60 or not getattr(self.settings.settings, "auto_backup_saves", True) or not IS_LINUX:
            return
        threading.Thread(target=self.backup_saves, args=(entry_id, "auto", True, saves.AUTO_MAX_BYTES),
                         name=f"save-backup-{entry_id}", daemon=True).start()

    def restore_saves(self, entry_id: int, old_prefix: str) -> int:
        """Copy saves/settings from an old prefix into the current one (existing files are kept). Returns files copied."""
        old = Path(old_prefix)
        new = self.prefix_dir(entry_id)
        if not is_within(old, self.paths.prefixes) or not old.name.startswith(f"{new.name}.old-"):
            raise LibraryError("That is not an old prefix of this game.")
        if not prefix_ready(new):
            raise LibraryError("Start the game once first, so the new prefix exists.")
        src_user = old / "pfx" / "drive_c" / "users" / "steamuser"
        dst_user = new / "pfx" / "drive_c" / "users" / "steamuser"
        copied = 0
        for rel in self.SAVE_DIRS:
            src = src_user / rel
            if not src.is_dir():
                continue
            for f in src.rglob("*"):
                if f.is_file() and not f.is_symlink():
                    t = dst_user / rel / f.relative_to(src)
                    if t.exists():
                        continue
                    t.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(f, t)
                    copied += 1
        log.info("restored %d save/setting files for entry %s from %s", copied, entry_id, old)
        return copied

    def apply_diagnosis_fix(self, entry_id: int, kind: str, value: str) -> str:
        """Carry out a fix the assistant recommended; returns what was done (for the UI)."""
        e = self.get(entry_id)
        if kind == "enable_fix":
            if value.startswith("opt:"):
                cfg = e.compat_config
                cfg.options = sorted(set(cfg.options) | {value[4:]})
                e.compat = cfg.to_dict()
                self.repo.update(e)
                self.emit("library_changed", e.id)
            else:
                self.enable_fix(entry_id, value)
            return "Fix switched on — it is used the next time you press Play."
        if kind == "set_executable":
            self.set_executable(entry_id, value)
            return f"Play now starts {Path(value).name} (you confirm it on the next Play)."
        if kind == "add_args":
            self.update(entry_id, launch_args=advisor.with_game_args(e.launch_args or "", value))
            return f"Added {value} to the launch options."
        if kind == "launch_args":
            self.update(entry_id, launch_args=value)
            return "Launch options fixed."
        if kind == "winetricks":
            code = self.run_winetricks(entry_id, value.split(), wait=True)     # the button shows "Installing…"
            if code != 0:
                raise LibraryError(f"Installing {value} failed: " + self._winetricks_failure(entry_id, value)
                                   + " (winetricks' output is in the game's log.)")
            return f"Installed {value} into the game's prefix — press Play to test."
        if kind == "separate_prefix":
            msg = self.ensure_prefix_for(e)
            return (msg + " Press Play to test.") if msg else "The prefix already fits this Proton — press Play."
        if kind == "set_overrides":
            cfg = e.compat_config
            cfg.dll_overrides = value
            self.update(entry_id, compat=cfg.to_dict())
            return "DLL overrides changed — press Play to test."
        if kind == "restore_setup":                 # the setup of a run that worked (ezgd.library.history)
            import json as _json
            spec = _json.loads(value or "{}")
            exe = spec.pop("executable", None)
            changes = {k: v for k, v in spec.items() if k in ("proton_version", "launch_args", "compat")}
            if changes:
                self.update(entry_id, **changes)
            if exe and exe != e.executable:
                self.set_executable(entry_id, exe)
            done = [{"proton_version": "Proton", "launch_args": "launch options", "compat": "compatibility settings"}[k]
                    for k in changes] + (["executable"] if exe else [])
            return ("Back to the setup that worked (" + ", ".join(done) + ") — press Play to test.") if done else \
                "Nothing to change."
        if kind == "proton":
            if not any(p.name == value for p in self.protons()):
                raise LibraryError(f"{value} is not installed.")
            self.update(entry_id, proton_version=value)
            return f"The game now uses {value}."
        if kind in ("asset_case", "allow_settings_write"):
            from ezgd.library import game_files
            if not e.install_path or not e.executable or self.is_running(entry_id):
                raise LibraryError("Stop the game before repairing its assets.")
            self._inside_game(e, e.executable)
            try:
                if kind == "allow_settings_write":
                    return game_files.allow_settings_write(Path(e.executable).parent, value)
                return game_files.correct_case(Path(e.executable).parent, value)
            except (OSError, ValueError) as exc:
                raise LibraryError(str(exc)) from exc
        if kind == "repair_prefix":
            return self.repair_prefix(entry_id)
        if kind == "reset_prefix":
            old = self.rebuild_prefix(entry_id)
            return ("The old prefix was kept as " + Path(old).name + "; a fresh one is created on the next Play. "
                    "Afterwards Diagnose offers to copy your saves back.") if old else "There was no prefix to rebuild."
        if kind == "restore_saves":
            n = self.restore_saves(entry_id, value)
            return f"Copied {n} save/setting file(s) into the new prefix."
        if kind == "command":
            return "Command copied — paste it into a terminal (it asks for your password)."
        if kind in ("write_file", "copy_files", "edit", "copy_folder"):
            return self._file_fix(e, kind, value)
        raise LibraryError(f"unknown fix {kind}")

    def _game_root(self, e: LibraryEntry) -> Path:
        if e.install_path:
            return Path(e.install_path)
        return Path(e.executable).parent if e.executable else Path(".")

    def _inside_game(self, e: LibraryEntry, *paths: str | Path) -> None:
        root = self._game_root(e).resolve()
        for p in paths:
            rp = Path(p).resolve()
            if rp != root and not is_within(rp, root):
                raise LibraryError(f"Refusing to change {p}: it is outside the game's folder.")

    def _file_fix(self, e: LibraryEntry, kind: str, value: str) -> str:
        """File changes the assistant recommends — only inside the game's folder, always with a backup."""
        import json as _json
        from ezgd.installation.integrity import copy_tree_with_backup
        stamp = time.strftime("%Y%m%d-%H%M%S")
        if kind == "write_file":
            spec = _json.loads(value)
            p = Path(spec["path"])
            self._inside_game(e, p)
            if p.exists():
                shutil.copy2(p, p.with_name(f"{p.name}.ezgd-backup-{stamp}"))
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(spec["content"], "utf-8")
            log.info("%s: wrote %s", e.title, p)
            return f"Wrote {p.name}."
        if kind == "copy_files":
            pairs = _json.loads(value)
            for src, dst in pairs:
                self._inside_game(e, src, dst)
            for src, dst in pairs:
                s, d = Path(src), Path(dst)
                if d.exists():
                    d.rename(d.with_name(f"{d.name}.ezgd-backup-{stamp}"))
                if s.is_dir():
                    shutil.copytree(s, d)
                else:
                    shutil.copy2(s, d)
            log.info("%s: copied %d item(s) next to the game", e.title, len(pairs))
            return f"Copied {len(pairs)} file(s) next to the game."
        if kind == "edit":
            edits = _json.loads(value)
            for ed in edits:
                self._inside_game(e, ed["path"])
            backups = fixgen.backup_and_apply(edits)
            return "Changed the setting" + (f" (backup: {Path(backups[0]).name})" if backups else "") + "."
        if kind == "copy_folder":
            spec = _json.loads(value)
            self._inside_game(e, spec["src"], spec["dst"])
            n, bdir = copy_tree_with_backup(Path(spec["src"]), Path(spec["dst"]))
            log.info("%s: copied %s over the game (%d files, backup %s)", e.title, spec["src"], n, bdir)
            return f"Copied {n} file(s) into the game" + (f"; replaced files are kept in {bdir.name}" if bdir else "") \
                + "."
        raise LibraryError(f"unknown fix {kind}")

    def run_winetricks(self, entry_id: int, verbs: list[str], wait: bool = False, *, proton_name=None) -> int | None:
        """Install runtimes (e.g. vcrun2022, d3dx9) into the game's prefix — only when a diagnosis asks for them."""
        import re as _re
        if not verbs or not all(_re.fullmatch(r"[a-z0-9_]+", v) or v == "--force" for v in verbs):
            raise LibraryError("invalid winetricks verb")
        e = self.get(entry_id)
        prefix = self.prefix_dir(entry_id)
        if not prefix_ready(prefix) and not (wait and self.init_prefix(entry_id, prefix, proton_name)):
            raise LibraryError("The Proton prefix does not exist yet — launch the game once first.")
        proton = self._proton_named(e, proton_name)
        wt = shutil.which("winetricks")
        if proton is None or not wt:
            raise LibraryError("winetricks is not installed (Settings → System check → Install missing tools).")
        blocked = self._dotnet_blocker(proton, verbs)
        if blocked:
            raise LibraryError(blocked)
        env = winetricks_env(proton, prefix)
        log_path = self.paths.logs / f"game-{entry_id}.log"
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} winetricks {' '.join(verbs)}\n")
        proc = self._spawn(launcher.LaunchPlan(winetricks_command(wt, verbs, prefix), str(prefix), env, "winetricks"), log_path)
        if wait:                                     # "Fix my game" tests the game right after: wait for it
            try:
                return proc.wait(timeout=1800)
            except subprocess.TimeoutExpired:
                launcher.terminate(proc)
                raise LibraryError(f"winetricks {' '.join(verbs)} did not finish within 30 minutes.")
        return None

    @staticmethod
    def _trial_pids(proc, prefix: Path) -> set[int]:
        """A test's processes: its process group (it was started in a session of its own) and whatever runs on
        its throw-away prefix."""
        found = set(_prefix_processes(prefix))
        if IS_LINUX:
            for d in Path("/proc").iterdir():
                if not d.name.isdigit():
                    continue
                try:
                    if int((d / "stat").read_text().rsplit(")", 1)[1].split()[2]) == proc.pid:
                        found.add(int(d.name))
                except (OSError, ValueError, IndexError):
                    continue
        return found

    perf_baseline: dict = {}             # entry id → the current setup's measured frame times (runs badly)

    def _judge_symptom(self, entry_id: int, result: dict, cand: dict, symptom: str, seen: dict | None,
                       perf: dict | None) -> None:
        """A run that kept going is a success only when the reported problem is gone: what the probe saw becomes the
        verdict ("symptom": it ran, the problem is still there; it could not be checked is said too)."""
        if seen is not None:
            result["probe"] = seen
        if perf is not None:
            result["perf"] = perf
        if result.get("outcome") != "ran":
            return
        if symptom in ("no_sound", "controller", "online"):
            if seen is None:
                result.update(outcome="symptom", detail="The reported problem could not be checked.")
                return
            if seen.get("ok") is True:
                if seen:
                    result["detail"] += f" — {seen['detail']}"
                return
            what = "but " if seen.get("ok") is False else "but this could not be checked: "
            result.update(outcome="symptom", detail=f"kept running, {what}{seen['detail']}")
            return
        # runs badly: measured against the current setup's run
        if perf is None:
            result.update(outcome="symptom", detail="kept running, but its frame times could not be measured "
                                                    "(MangoHud is needed, and a run long enough to log)")
            return
        if not cand["overrides"]:
            self.perf_baseline = {**self.perf_baseline, entry_id: perf}
            found = probes.causes(perf)
            if found and found[0][0] == "fine":
                result["detail"] += f" — {found[0][1]}"
            else:
                result.update(outcome="symptom", detail="kept running; measured: " + "; ".join(w for _k, w in found)
                              if found else f"kept running at {perf['fps']:.0f} FPS (1 % low {perf['low1']:.0f})")
            return
        base = self.perf_baseline.get(entry_id)
        if base is None:
            result.update(outcome="symptom", missing_baseline=True, detail="No baseline frame times to compare with.")
            return
        better, how = probes.smoother(perf, base)
        if better:
            result["detail"] += f" — smoother: {how}"
        else:
            result.update(outcome="symptom", detail=f"kept running, but not smoother: {how}")

    def _system_log(self, entry_id: int, since: float, pids: set[int] | None = None,
                    executable: str | None = None) -> tuple[list, str]:
        """What the kernel and the graphics driver logged about a run since ``since`` (ezgd.library.syslog):
        (events, the marker lines for its log — "" when there is nothing to say)."""
        from ezgd.library import syslog
        if not IS_LINUX:
            return [], ""
        try:
            exe = Path(executable or self.get(entry_id).executable or "")
            events, readable = syslog.read(since, time.time(), syslog.run_names(exe) if exe.name else set(), pids)
        except Exception:
            log.exception("reading the system log failed")
            return [], ""
        return events, syslog.markers(events, readable)

    def _trace_calls_in(self, entry_id: int, prefix: Path, proton_name: str | None = None) -> None:
        """A closer look: in the test copy only, Wine is told which calls to trace (RELAY_CALLS)."""
        e = self.get(entry_id)
        proton = self._proton_named(e, proton_name)
        if proton is None or not prefix_ready(prefix):
            return
        try:
            env = {**os.environ, **winetricks_env(proton, prefix), "WINEDEBUG": "-all"}
            subprocess.run([env["WINE"], "reg", "add", r"HKCU\Software\Wine\Debug", "/v", "RelayInclude", "/t",
                            "REG_SZ", "/d", self.RELAY_CALLS, "/f"], env=env, capture_output=True, timeout=60)
            subprocess.run([env["WINESERVER"], "-w"], env=env, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError, FileNotFoundError) as exc:
            log.info("could not set up call tracing for the closer look: %s", exc)

    def import_reg(self, entry_id: int, prefix: Path, files: list[str], proton_name: str | None = None) -> None:
        """Import .reg files (the release's own: what its installer would have written) into ``prefix`` — a test
        copy, or the game's real prefix once the test showed they help. Only files inside the game's folder."""
        e = self.get(entry_id)
        root = Path(e.install_path or Path(e.executable or ".").parent)
        proton = self._proton_named(e, proton_name)
        if proton is None:
            raise LibraryError("No Proton to import the registry file with.")
        env = {**os.environ, **winetricks_env(proton, prefix), "WINEDEBUG": "-all"}
        for f in files:
            p = Path(f)
            if not p.is_file() or not is_within(p, root):
                raise LibraryError(f"{p.name} is not a file in the game's folder")
            win = "Z:" + str(p.resolve()).replace("/", "\\")
            r = subprocess.run([env["WINE"], "regedit", "/S", win], env=env, capture_output=True, timeout=120)
            log.info("%s: imported %s into %s (exit %s)", e.title, p.name, prefix.name, r.returncode)
        subprocess.run([env["WINESERVER"], "-w"], env=env, capture_output=True, timeout=60)

    def _dotnet_blocker(self, proton, verbs: list[str]) -> str | None:
        """Why the .NET Framework cannot be installed with this Proton, or None. Proton-CachyOS 11.0-20260703 ships
        without Wine's .NET parts (fusion.dll, mscorwks.dll, ngen.exe): Microsoft's installer then fails registering
        its assemblies (error 1603) — with GE-Proton the same prefix installs it (Avatar: Frontiers of Pandora,
        2026-10-21)."""
        if not any(v.startswith("dotnet") for v in verbs):
            return None
        from ezgd.library.diagnose import proton_dlls
        have = proton_dlls(Path(proton.path), 32)
        if not have or "fusion.dll" in have:
            return None
        other = next((p for p in self.protons() if p.name != proton.name
                      and "fusion.dll" in proton_dlls(Path(p.path), 32)), None)
        return (f"{proton.name} does not include Wine's .NET parts (fusion.dll), so the .NET Framework cannot be "
                "installed with it. " + (f"{other.name} has them: switch this game to {other.name} (Properties → "
                                         "Proton version) and install again." if other else
                                         "Install GE-Proton (Settings → Advanced settings → Playing), use it for this game and install "
                                         "again."))

    _WT_REASONS = [
        (r"err:msi:.*returned 1603",
         "Microsoft's installer failed inside this game's prefix (Windows Installer error 1603). The .NET Framework "
         "rarely installs into a 64-bit Proton prefix, and most games do not need it (Proton has its own: Wine "
         "Mono). Run Diagnose first — it shows what the game really misses."),
        (r"(sha256sum mismatch|checksum mismatch|Checksum of .* is wrong)",
         "a downloaded installer was damaged or has changed — press it again; if it keeps failing, winetricks needs "
         "an update (it is fixed on its side)."),
        (r"(Could not resolve host|curl: \(\d+\)|Downloading .* failed|wget: unable|Name or service not known|"
         r"Connection timed out)", "the installer could not be downloaded — check the internet connection."),
        (r"(is (known to be )?broken|does not work (on|with)|not supported on|win64 prefix|64-bit WINEPREFIX.*not "
         r"supported)", "winetricks says this package does not work in this kind of prefix — usually it is not "
         "needed under Proton, which brings its own replacement."),
        (r"(returned empty string|wineserver: .*(failed|error)|Could not find wine|wine: could not load)",
         "Wine could not run in the game's prefix — it may be damaged: Diagnose → “Rebuild the prefix”."),
        (r"(No space left on device|ENOSPC)", "the drive is full."),
        (r"(cancel|aborted by user|User aborted)", "the installer was closed before it finished."),
    ]

    TRIAL_WINETRICKS_SECONDS = 900

    def _winetricks_into(self, entry_id: int, verbs: list[str], prefix: Path, log_path: Path,
                         proton_name: str | None = None) -> int:
        """Install winetricks verbs into a test copy of the prefix (with the Proton the test uses)."""
        import re as _re
        if not all(_re.fullmatch(r"[a-z0-9_]+", v) or v == "--force" for v in verbs):
            return 2
        e = self.get(entry_id)
        proton = self._proton_named(e, proton_name)
        wt = shutil.which("winetricks")
        if proton is None or not wt:
            return 127
        if self._dotnet_blocker(proton, verbs):
            return 3
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} winetricks {' '.join(verbs)} (test copy)\n")
        proc = self._spawn(launcher.LaunchPlan(winetricks_command(wt, verbs, prefix), str(prefix), winetricks_env(proton, prefix),
                                                  "winetricks"), log_path)
        try:
            return proc.wait(timeout=self.TRIAL_WINETRICKS_SECONDS)
        except subprocess.TimeoutExpired:
            launcher.terminate(proc)
            return 124

    def _winetricks_failure(self, entry_id: int, verbs: str, log_path: Path | None = None) -> str:
        """Why the last winetricks run failed, in words (from its output in the game's log)."""
        import re as _re
        if log_path is not None:
            try:
                with log_path.open("rb") as source:
                    source.seek(max(0, log_path.stat().st_size - 512 * 1024))
                    tail = source.read(512 * 1024).decode("utf-8", "replace")
            except OSError:
                tail = ""
        else:
            tail = self._log_tail(entry_id, 512 * 1024)
        text = tail.rsplit(f" winetricks {verbs}", 1)[-1][-200000:]
        for rx, why in self._WT_REASONS:
            if _re.search(rx, text, _re.I):
                return why
        m = _re.search(r"command .*?(\w[\w.\-]*\.exe)\b.* returned status (\d+)", text)
        if m:                                          # winetricks' own summary of what failed
            return f"the installer {m.group(1)} stopped with error {m.group(2)}."
        # the last line that says something (not winetricks' "-----" separators)
        last = [ln.strip() for ln in text.splitlines() if _re.search(r"[A-Za-z]{3}", ln)
                and not ln.startswith(("===", "fixme:")) and ":fixme:" not in ln][-1:]
        return ("winetricks stopped with an error" + (f": “{last[0][:160]}”" if last else "") + ".")

    def reset_prefix(self, entry_id: int) -> None:
        if self.is_running(entry_id):
            raise LibraryError("Stop the game first.")
        d = self.prefix_dir(entry_id)
        if d.exists():
            self.backup_saves(entry_id, "before-reset", quiet=True)
            if not is_within(d, self.paths.prefixes) or d.resolve() == self.paths.prefixes.resolve():
                raise LibraryError("Refusing to delete a folder outside the app's prefixes.")
            shutil.rmtree(d)

    # ------------------------------------------------- organising
    def organize(self, entry_id: int, *, favorite: bool | None = None, hidden: bool | None = None,
                 collections: list[str] | None = None, note: str | None = None) -> LibraryEntry:
        """Favourite / hide / put a game into collections (names are trimmed; an empty list takes it out of all) /
        keep the user's note about it."""
        e = self.get(entry_id)
        org = dict(e.organize or {})
        if favorite is not None:
            org["favorite"] = bool(favorite)
        if hidden is not None:
            org["hidden"] = bool(hidden)
        if collections is not None:
            names: list[str] = []
            for c in collections:
                c = " ".join(str(c).split())[:40]
                if c and c.casefold() not in {n.casefold() for n in names}:
                    names.append(c)
            org["collections"] = names
        if note is not None:
            org["note"] = note.strip()[:4000]
        e.organize = {k: v for k, v in org.items() if v}
        self.repo.update(e)
        self.emit("library_changed", e.id)
        return e

    def collections(self) -> list[str]:
        """Every collection name in use (A–Z)."""
        names = {c for e in self.repo.all() for c in e.collections}
        return sorted(names, key=str.casefold)

    # ------------------------------------------------- Steam overlay
    def _runner_shortcut(self, e: LibraryEntry) -> tuple[Path, str, int]:
        exe, _args = steamrun.runner()
        opts = steamrun.launch_options(e.id)
        return exe, opts, steam.shortcut_appid(f'"{exe}"', e.title)

    def _game_files(self, e: LibraryEntry) -> dict:
        """What identifies this game in someone else's Steam shortcut (see steam.same_game_shortcut)."""
        folder = e.install_path or (str(Path(e.executable).parent) if e.executable else None)
        return {"title": e.title, "game_exe": e.executable, "game_dir": folder, "entry_id": e.id,
                "live_ids": {x.id for x in self.repo.all()}}

    def _add_runner_shortcut(self, root: Path, user: str, e: LibraryEntry) -> int:
        exe, opts, _ = self._runner_shortcut(e)
        files = self._game_files(e)
        return steam.add_shortcut(root, user, name=e.title, exe=exe, start_dir=exe.parent, launch_options=opts,
                                  game_exe=files["game_exe"], game_dir=files["game_dir"], live_ids=files["live_ids"])

    def talks_to_steam_itself(self, e: LibraryEntry) -> bool:
        """OnlineFix's fix uses the running Steam client itself. Started by Steam (or told a Steam game id) it
        switches to its "Steamworks activation", which changes Steam's own data — on 2026-10-11 that left Steam
        crashing on every start until it was fully reinstalled. Such games are only ever started by the app."""
        if e.source == "onlinefix":
            return True
        if not e.executable:
            return False
        exe = Path(e.executable)
        try:
            if suggest_dll_overrides(exe).onlinefix:
                return True
            root = Path(e.install_path) if e.install_path else exe.parent
            for folder in {exe.parent, root}:
                if folder.is_dir() and any((folder / n).exists() for n in ("OnlineFix.ini", "OnlineFix64.dll",
                                                                            "OnlineFix.dll")):
                    return True
        except OSError:
            pass
        return self.onlinefix_ids(e)[0] is not None       # deeper in the folder (Unreal's Steamworks folder)

    @staticmethod
    def onlinefix_app_id(e: LibraryEntry) -> int | None:
        """The Steam app OnlineFix's fix connects to Steam as (``FakeAppId`` in OnlineFix.ini, usually 480 =
        Spacewar). Steam shows the player as playing that app, so the overlay must use it as the game id too: the
        overlay without a game id is friends-list only, and a different id (the shortcut's) makes OnlineFix ask
        for its "Steamworks activation"."""
        return LibraryManager.onlinefix_ids(e)[0]

    @staticmethod
    def onlinefix_ids(e: LibraryEntry) -> tuple[int | None, int | None]:
        """(FakeAppId, RealAppId) from the game's OnlineFix.ini — next to the exe, or anywhere in the game folder
        (Unreal games keep it in Engine/Binaries/ThirdParty/Steamworks/…)."""
        import configparser
        if not e.executable:
            return None, None
        exe = Path(e.executable)
        cands = [exe.parent / "OnlineFix.ini", *(p / "OnlineFix.ini" for p in list(exe.parents)[:3])]
        if e.install_path:
            root = Path(e.install_path)
            cands.insert(1, root / "OnlineFix.ini")
            key = str(root)
            hit = _OF_INI_CACHE.get(key)
            if hit is None or time.monotonic() - hit[0] > 120:        # a game folder can hold 100 000 files
                try:
                    found = [p for p in root.glob("**/OnlineFix.ini") if ".ezgd-backup-" not in str(p)][:5]
                except OSError:
                    found = []
                hit = _OF_INI_CACHE[key] = (time.monotonic(), found)
            cands += hit[1]
        for ini in cands:
            try:
                if not ini.is_file():
                    continue
                cp = configparser.ConfigParser(strict=False, interpolation=None)
                cp.read_string(ini.read_text("utf-8", "replace"))
                fake = cp.get("Main", "FakeAppId", fallback="").strip()
                real = cp.get("Main", "RealAppId", fallback="").strip()
                if fake.isdigit() and int(fake) > 0:
                    return int(fake), (int(real) if real.isdigit() else None)
            except (OSError, configparser.Error, ValueError):
                continue
        return None, None

    def onlinefix_env(self, e: LibraryEntry) -> dict[str, str]:
        """Steam ids for an OnlineFix game whose fix runs as the genuine app (FakeAppId == RealAppId, e.g. a free
        Friend's Pass installed in Steam): exactly what Steam itself passes when it starts that game — without
        them the Steam API finds no app id and the game quits at once (Little Nightmares III, exit code 53)."""
        if not self.talks_to_steam_itself(e):
            return {}
        fake, real = self.onlinefix_ids(e)
        if fake and fake == real and fake != 480:
            return {"SteamAppId": str(fake), "SteamGameId": str(fake), "SteamOverlayGameId": str(fake)}
        return {}

    def steam_overlay_status(self, entry_id: int) -> dict:
        """Can Play go through Steam (so the Steam overlay works)? ``ready``: Steam already knows the shortcut."""
        e = self.get(entry_id)
        out = {"use": False, "ready": False, "steam_running": False, "reason": ""}
        try:                                       # OnlineFix's fix only works with the Steam client running
            out["needs_steam"] = IS_LINUX and self.talks_to_steam_itself(e) and steam.steam_command() is not None
            out["steam_running"] = steam.is_steam_running()
        except Exception:
            out["needs_steam"] = False
        if not self.settings.settings.launch_through_steam:
            out["reason"] = "switched off in Settings"
            return out
        if self.settings.settings.own_overlay:
            # our overlay: the game is still added to Steam (it is in the Steam library), but Play starts it here,
            # with Steam's overlay loaded by the app (_add_overlay) and the Steam button kept for the quick menu —
            # unless Steam would take a Steam Controller's gamepad away from it (pad_needs_steam, below)
            out["add_only"] = True
        elif "no_steam_overlay" in e.compat_config.fixes:
            out["reason"] = "the Steam overlay is off for this game"
            return out
        root = self.steam_root()
        if root is None or steam.steam_command() is None:
            out["reason"] = "Steam is not installed"
            return out
        if not steam.steam_users(root):
            out["reason"] = "nobody has signed in to Steam on this computer yet"
            return out
        if not e.executable:
            out["reason"] = "no executable chosen"
            return out
        exe, opts, appid = self._runner_shortcut(e)
        ready = steam.has_shortcut(root, appid, exe, opts)
        if not ready:
            copy = steam.steam_copy_of(root, **self._game_files(e))
            if copy is not None:                  # never a second entry for the same game in Steam
                out["reason"] = (f"Steam already has it as “{copy['name']}” "
                                 + ("for another copy in your Library" if copy["by_app"] else "(added outside the app)"))
                out["in_steam_as"] = copy["name"]
                return out
        out.update(use=True, ready=ready, steam_running=steam.is_steam_running(), appid=appid)
        if out.get("add_only") and ready and self.pad_needs_steam(e):
            del out["add_only"]                    # our overlay: through Steam all the same, for the gamepad
            out["for_pad"] = True
        return out

    def pad_needs_steam(self, e: LibraryEntry) -> bool:
        """Does a Valve controller get its gamepad in ``e`` only when Steam starts the game? An OnlineFix game signs in
        to Steam as Spacewar (480), and Steam then turns the virtual pad off for every layout — the game's own one
        asked for included — unless Steam started that game itself. Measured in a friend's Steam logs (new Steam
        Controller, Steam 1792618285, 2026-10-29): Clair Obscur started by the app lost its pad ~2 s in, four starts out
        of four ("mapping uses xinput : false"); through its shortcut it kept it ("uses xinput : true (warmed config for
        app <shortcut>)"). Only while the app keeps the game's layout (Spacewar's own makes no gamepad either way)."""
        return IS_LINUX and steaminput.enabled() and self.settings.settings.steam_input_layout \
            and self.talks_to_steam_itself(e) and e.controller_profile != "native" \
            and (e.controller_profile == "steam" or bool(steam.valve_controllers()))

    def start_steam(self, timeout: float = 90.0) -> bool:
        """Start the Steam client in the background (on the user's Play) and wait until it is up and signed in."""
        if steam.is_steam_running():
            return True
        cmd = steam.steam_command()
        if cmd is None:
            return False
        import subprocess
        subprocess.Popen(cmd + ["-silent"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if steam.is_steam_running():
                time.sleep(12)                 # signing in takes a few seconds after the process is there
                return True
            time.sleep(1)
        return False

    def prepare_steam_shortcuts(self, restart_steam: bool = False) -> dict:
        """Add a play-mode shortcut for every game that can be played (except OnlineFix games), for every user.

        Only ever on the user's request (Play → "Restart Steam and play"). Steam must not be running while
        shortcuts.vdf is written (it would overwrite it when it exits); with ``restart_steam`` it is closed first.
        Every write is verified and backed up (:func:`steam.write_shortcuts`), and after a restart a watch puts
        the old list back by itself if Steam does not stay up."""
        root = self.steam_root()
        if root is None:
            raise LibraryError("Steam installation not found (set its folder in Settings).")
        was_running = steam.is_steam_running()
        if was_running:
            if not restart_steam:
                raise LibraryError("Steam is running; it has to be closed to add the games to it.")
            if not steam.shutdown_steam():
                raise LibraryError("Steam did not close. Close it yourself (Steam → Exit), then press Play again.")
        users = steam.steam_users(root)
        files = {u: root / "userdata" / u / "config" / "shortcuts.vdf" for u in users}
        before = {u: (f.read_bytes() if f.exists() else None) for u, f in files.items()}
        added = 0
        skipped: list[dict] = []
        try:
            for e in self.repo.all():
                if not e.executable:
                    continue
                _exe, _opts, appid = self._runner_shortcut(e)
                try:
                    for user in users:
                        self._add_runner_shortcut(root, user, e)
                except steam.SteamDuplicateError as dup:  # already in Steam: not a second time
                    log.info("Steam: %s not added — %s", e.title, dup)
                    skipped.append({"title": e.title, "in_steam_as": dup.existing, "by_app": dup.by_app})
                    continue
                if e.steam_shortcut_appid != appid:
                    e.steam_shortcut_appid = appid
                    self.repo.update(e)
                added += 1
        except steam.SteamFileError as exc:
            self._put_back(files, before)
            raise LibraryError(str(exc)) from exc
        log.info("Steam shortcuts written for %d game(s) (%d user(s)); Steam %s", added, len(users),
                 "was restarted" if was_running else "was not running")
        threading.Thread(target=self._watch_steam, args=(files, before), name="steam-safety", daemon=True).start()
        return {"games": added, "users": len(users), "restarted": was_running, "skipped": skipped}

    @staticmethod
    def _put_back(files: dict, before: dict) -> None:
        """Restore Steam's shortcut lists exactly as they were (Steam closed)."""
        for user, f in files.items():
            old = before.get(user)
            try:
                if old is None:
                    f.unlink(missing_ok=True)
                else:
                    tmp = f.with_suffix(".ezgd-tmp")
                    tmp.write_bytes(old)
                    os.replace(tmp, f)
            except OSError:
                log.exception("could not restore %s", f)

    STEAM_START_SECONDS = 120          # Steam must come up within this time after our change …
    STEAM_STAY_SECONDS = 180           # … and keep running this long, or the change is undone

    def _watch_steam(self, files: dict, before: dict) -> None:
        """Safety net: if Steam does not start and stay up after the shortcuts were added, undo them."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < self.STEAM_START_SECONDS and not steam.is_steam_running():
            time.sleep(2)
        healthy = steam.is_steam_running()
        if healthy:
            down_since = None
            t1 = time.monotonic()
            while time.monotonic() - t1 < self.STEAM_STAY_SECONDS:
                time.sleep(3)
                if steam.is_steam_running():
                    down_since = None
                elif down_since is None:
                    down_since = time.monotonic()
                elif time.monotonic() - down_since > 25:      # gone (not just Steam's own self-update restart)
                    healthy = False
                    break
        if healthy:
            log.info("Steam is running normally with the added games")
            return
        log.warning("Steam did not stay up after adding games to it — putting its shortcut list back")
        deadline = time.monotonic() + 120
        while steam.is_steam_running() and time.monotonic() < deadline:
            time.sleep(2)                               # only touch its files while it is closed
        if steam.is_steam_running():
            self.emit("notify", ("Steam needs a check", "Steam did not run normally after the games were added. "
                                 "Close Steam, then use Settings → Advanced settings → Playing → Remove the app's games from Steam."))
            return
        self._put_back(files, before)
        self.settings.set("launch_through_steam", False)
        self.emit("notify", ("Steam was put back", "Steam did not start normally after your games were added, so "
                             "the app restored Steam's game list exactly as it was and switched the full overlay "
                             "off. Steam can be started again."))

    def check_steam_shortcuts(self) -> str | None:
        """At start: take out shortcuts an older version wrote with an .exe as icon (they crash Steam's Library)."""
        root = self.steam_root()
        if root is None or not steam.risky_app_shortcuts(root):
            return None
        if steam.is_steam_running():
            return ("Steam has games added by an older version of this app that can make Steam's Library crash. "
                    "Use Settings → Advanced settings → Playing → Remove the app's games from Steam (it closes Steam first).")
        try:
            n = steam.repair_risky_app_shortcuts(root)
        except steam.SteamFileError as exc:
            log.warning("could not repair Steam shortcuts: %s", exc)
            return None
        for e in self.repo.all():
            if e.steam_shortcut_appid:
                e.steam_shortcut_appid = None
                self.repo.update(e)
        log.warning("removed %d crash-prone Steam shortcut(s) written by an older version", n)
        return f"Removed {n} game shortcut(s) an older version of this app had added to Steam (they could crash Steam's Library)."

    def remove_steam_shortcuts(self, restart_steam: bool = False) -> int:
        """Undo: remove every game this app added to Steam (Steam closed; with ``restart_steam`` it is closed)."""
        root = self.steam_root()
        if root is None:
            return 0
        if steam.is_steam_running():
            if not restart_steam:
                raise LibraryError("Close Steam first (Steam → Exit) — it rewrites its game list when it exits.")
            if not steam.shutdown_steam():
                raise LibraryError("Steam did not close. Close it yourself (Steam → Exit) and try again.")
        try:
            n = steam.remove_app_shortcuts(root)
        except steam.SteamFileError as exc:
            raise LibraryError(str(exc)) from exc
        for e in self.repo.all():
            if e.steam_shortcut_appid:
                e.steam_shortcut_appid = None
                self.repo.update(e)
        log.info("removed %d app shortcut(s) from Steam", n)
        return n

    def launch_via_steam(self, entry_id: int) -> dict:
        """Play through the game's Steam shortcut: Steam starts play mode, so the overlay is in the game."""
        if getattr(self, "script_trial", None) == entry_id:
            raise LibraryError("Wait for the script test to finish before playing.")
        e = self.get(entry_id)
        if self.is_running(entry_id):
            raise LibraryError(f"{e.title} is already running.")
        st = self.steam_overlay_status(entry_id)
        if not st.get("ready"):
            raise LibraryError("Steam does not know this game yet (" + (st.get("reason") or "shortcut missing") + ").")
        if self.before_play:
            self.before_play()
        e.executable_trusted = True                  # confirmed in the app just now
        self.repo.update(e)
        steam.open_steam_url(f"steam://rungameid/{steam.shortcut_rungameid(st['appid'])}")
        log.info("%s started through Steam (shortcut %s)", e.title, st["appid"])
        self.emit("game_state", {"id": e.id, "running": False, "preparing": True})
        return {"appid": st["appid"]}

    def add_to_steam(self, entry_id: int, user_id: str | None = None) -> int:
        e = self.get(entry_id)
        if not e.executable:
            raise LibraryError("Select the game's executable first.")
        root = self.steam_root()
        if root is None:
            raise LibraryError("Steam installation not found (set its folder in Settings).")
        users = steam.steam_users(root)
        user = user_id or (users[0] if len(users) == 1 else None)
        if user is None:
            raise LibraryError("Several Steam accounts were found; choose one." if users else
                               "No Steam user profile found; start Steam once and sign in.")
        # the shortcut starts the game through this app (play mode): the same Proton setup and fixes as Play,
        # and Windows games work without configuring a compatibility tool in Steam
        try:
            appid = self._add_runner_shortcut(root, user, e)
        except steam.SteamFileError as exc:          # (also: already in Steam — it says under which name)
            raise LibraryError(str(exc)) from exc
        e.steam_shortcut_appid = appid
        self.repo.update(e)
        self.emit("library_changed", e.id)
        return appid

    # ----------------------------------------------------------- installers
    def _repack_for(self, e: LibraryEntry) -> repack.Repack | None:
        for root in (e.setup.get("root"), e.install_path, e.download_path):
            rep = repack.detect(root) if root else None
            if rep is not None:
                return rep
        return None

    def _is_installer_release(self, e: LibraryEntry, rep: repack.Repack) -> bool:
        """A setup.exe with data files next to a playable game is that game's own extra, not a repack."""
        if rep.kind != "inno" or e.source == "fitgirl":
            return True
        return not repack._has_game_exe(rep.root)

    def installer_info(self, entry_id: int) -> dict | None:
        """The game's installer state: pending (run setup.exe first), installing, installed (repack files left)."""
        e = self.get(entry_id)
        st = dict(e.setup or {})
        if entry_id in self._installers:              # running (or exited and about to be reaped)
            return {**st, "state": "installing"}
        if st.get("state") == "installing":          # the app was closed while the installer ran
            if _prefix_processes(self.prefix_dir(entry_id)):
                return {**st, "state": "installing", "detached": True}   # still running on its own: wait for it
            info = {"target": st.get("target", ""), "started": st.get("started", 0), "root": st.get("root", "")}
            self._installer_exited(entry_id, info, None, None)
            e = self.get(entry_id)
            st = dict(e.setup or {})
        if st.get("state") == "installed":
            root = Path(st.get("root") or "")
            left = bool(st.get("root")) and root.is_dir() and repack.detect(root) is not None
            return {**st, "repack_left": left, "repack_bytes": repack.detect(root).data_bytes if left else 0}
        rep = self._repack_for(e)
        if rep is None or not self._is_installer_release(e, rep):
            if st:
                e.setup = {}
                self.repo.update(e)
            return None
        target = repack.install_target(Path(self.settings.settings.install_dir), e.title, rep.root)
        info = {**rep.to_dict(), "state": "pending", "target": str(target), "last_result": st.get("last_result")}
        if st.get("state") != "pending" or st.get("root") != str(rep.root):
            e.setup = {"state": "pending", "root": str(rep.root), "kind": rep.kind,
                       **({"last_result": st["last_result"]} if st.get("last_result") else {})}
            self.repo.update(e)
            self.emit("library_changed", e.id)
        return info

    def verify_repack(self, entry_id: int) -> dict:
        e = self.get(entry_id)
        rep = self._repack_for(e)
        if rep is None:
            raise LibraryError("No repack files were found for this game.")
        return repack.verify_md5(rep)

    def run_installer(self, entry_id: int, confirmed: bool) -> dict:
        """Run the repack's setup.exe (only after the user confirmed it), preset to install into the app's folder."""
        e = self.get(entry_id)
        if not confirmed:
            raise LibraryError("Running the installer needs your confirmation first.")
        if self.is_running(entry_id):
            raise LibraryError(f"{e.title} is already running.")
        rep = self._repack_for(e)
        if rep is None:
            raise LibraryError("No installer was found for this game (setup.exe with its data files). If you moved "
                               "the files, use Change install folder… to point the app at them.")
        target = repack.install_target(Path(self.settings.settings.install_dir), e.title, rep.root)
        target.parent.mkdir(parents=True, exist_ok=True)
        compat = CompatConfig.from_dict(e.compat)
        compat.fixes = []                           # the game's fixes are for the game, not its installer
        method = e.launch_method if e.launch_method is not LaunchMethod.STEAM else LaunchMethod.AUTO
        try:
            plan = self.launch_plan(entry_id, {"executable": str(rep.setup), "launch_args": "", "steam_app_id": None,
                                               "compat": compat.to_dict(), "launch_method": method})
        except launcher.LaunchError as exc:
            raise LibraryError(str(exc)) from exc
        plan.argv = plan.argv + [f"/DIR={repack.windows_path(target)}"]
        if "PRESSURE_VESSEL_FILESYSTEMS_RW" in plan.env:     # the container must see the destination too
            plan.env["PRESSURE_VESSEL_FILESYSTEMS_RW"] += ":" + str(target.parent)
        plan.description = f"installer ({rep.label}) · " + plan.description
        log_path = self.paths.logs / f"game-{e.id}.log"
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} {plan.description}\n"
                     f"{launcher.display_command(plan)}\n")
        proc = self._spawn(plan, log_path)
        started = time.time()
        self._processes[e.id] = (proc, time.monotonic(), plan, log_path)
        self._installers[e.id] = {"target": str(target), "started": started, "root": str(rep.root)}
        e.setup = {"state": "installing", "root": str(rep.root), "kind": rep.kind, "target": str(target),
                   "started": started}
        self.repo.update(e)
        log.info("installer for %s started: %s → %s", e.title, rep.setup, target)
        self.emit("game_state", {"id": e.id, "running": True, "installing": True})
        self.emit("library_changed", e.id)
        return {"target": str(target), "setup": str(rep.setup)}

    def _installer_exited(self, entry_id: int, info: dict, code: int | None, log_path: Path | None) -> None:
        e = self.repo.get(entry_id)
        if e is None:
            return
        prefix = self.prefix_dir(entry_id)
        pfx = next((p for p in (prefix / "pfx", prefix / "wine", prefix) if (p / "system.reg").exists()), None)
        root = Path(info.get("root") or ".")
        found = repack.find_installed(Path(info.get("target") or root), pfx, float(info.get("started") or 0),
                                      e.title, exclude=root)
        if log_path is not None:
            try:
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(f"\n=== installer exited with code {code}; installed game: {found or 'not found'}\n")
            except OSError:
                pass
        st = {"root": str(root), "kind": (e.setup or {}).get("kind"), "exit_code": code}
        if found is not None:
            e.install_path = str(found)
            hint = None
            if e.game_id:
                g = self.games.get(e.game_id)
                hint = g.extra.get("launch_exe_hint") if g else None
            best = next((c for c in rank(find_executables(found), found, e.title, hint) if c.kind == "game"), None)
            if best is not None:
                e.executable = str(best.path)
                e.executable_trusted = False           # Play still asks once before running it
            e.status = LibraryStatus.INSTALLED if e.executable else LibraryStatus.EXTRACTED
            e.setup = {**st, "state": "installed", "installed_to": str(found), "installed_at": time.time()}
            e.notes = None
            self.repo.update(e)
            log.info("installer for %s finished: game in %s, executable %s", e.title, found, e.executable)
            self.emit("notify", ("Game installed", f"{e.title} is installed — " +
                                 ("press Play." if e.executable else "choose its executable in Library.")))
        else:
            why = ("The installer was closed before it finished, or it installed somewhere the app could not find. "
                   "Run it again, or use Change install folder… to point the app at the installed game.")
            e.setup = {**st, "state": "pending", "last_result": why}
            self.repo.update(e)
            self.emit("notify", ("Installer closed", f"{e.title}: no installed game was found."))
        self.emit("game_state", {"id": entry_id, "running": False, "installing": False,
                                 "installed": found is not None})
        self.emit("library_changed", entry_id)

    def delete_repack(self, entry_id: int) -> int:
        """Delete the repack files after the game is installed; returns the bytes freed."""
        from ezgd.core.fsutil import dir_size
        from ezgd.installation.volumes import volume_of
        e = self.get(entry_id)
        st = e.setup or {}
        if st.get("state") != "installed" or not st.get("root"):
            raise LibraryError("Install the game first — the repack files are needed until then.")
        if self.is_running(entry_id):
            raise LibraryError("Stop the game first.")
        root = Path(st["root"])
        installed = Path(e.install_path or "")
        targets = [root] if root.exists() else []
        if e.download_path and Path(e.download_path).is_file():
            dp = Path(e.download_path)
            v = volume_of(dp)
            targets += [p for p in dp.parent.iterdir() if v is not None and (pv := volume_of(p)) is not None
                        and pv.set_key == v.set_key] if v is not None else [dp]
        freed = 0
        for t in targets:
            if installed and (t.resolve() == installed.resolve() or is_within(installed, t)):
                raise LibraryError("The game was installed inside the repack folder, so it cannot be deleted.")
            if not self.safe_to_delete(t):
                raise LibraryError(f"Refusing to delete {t}: it is outside the app's download and installation "
                                   "folders. Delete it yourself if you are sure.")
            other = self.shared_with(e.id, t)
            if other:
                raise LibraryError(f"Refusing to delete {t}: “{other}” in your Library uses it too.")
        for t in targets:
            size = dir_size(t)
            if t.is_dir():
                shutil.rmtree(t)
            elif t.exists():
                t.unlink()
            freed += size
        if e.download_path and not Path(e.download_path).exists():
            e.download_path = None
        e.setup = {**st, "root": None, "repack_deleted": True}
        self.repo.update(e)
        self.emit("library_changed", e.id)
        return freed

    # --------------------------------------------------------------- removal
    def safe_to_delete(self, path: Path) -> bool:
        """Only folders below the configured download/install roots may be deleted by the app."""
        s = self.settings.settings
        roots = [Path(s.install_dir), Path(s.download_dir), self.paths.prefixes]
        rp = Path(os.path.realpath(path))
        for r in roots:
            rr = Path(os.path.realpath(r))
            if rp != rr and is_within(rp, rr):
                return True
        return False

    def shared_with(self, entry_id: int, path: Path | str) -> str | None:
        """The title of another Library game that uses ``path`` — the same folder or file, one inside it, or one
        around it — else None. Deleting it would delete (part of) that game: uninstalling a game whose folder held
        another entry's folder only looked one way, and Remove + "delete files" did not look at all."""
        rp = os.path.realpath(path)
        for o in self.all():
            if o.id == entry_id:
                continue
            for q in (o.install_path, o.download_path):
                if q and (is_within(q, rp) or is_within(rp, q)):
                    return o.title
        return None

    def remove(self, entry_id: int, delete_files: bool = False) -> list[str]:
        e = self.get(entry_id)
        if self.is_running(entry_id):
            raise LibraryError("Stop the game before removing it.")
        deleted: list[str] = []
        if delete_files:
            for p in {e.install_path, e.download_path} - {None}:
                path = Path(p)
                if not path.exists():
                    continue
                if not self.safe_to_delete(path):
                    raise LibraryError(f"Refusing to delete {path}: it is outside the app's download and "
                                       f"installation folders. Delete it manually if you are sure.")
                other = self.shared_with(e.id, path)
                if other:
                    raise LibraryError(f"Refusing to delete {path}: “{other}” in your Library uses it too. Remove "
                                       "the game without deleting files, or remove “" + other + "” first.")
            for p in {e.install_path, e.download_path} - {None}:
                path = Path(p)
                if path.is_dir():
                    shutil.rmtree(path)
                    deleted.append(str(path))
                elif path.exists():
                    path.unlink()
                    deleted.append(str(path))
        self.repo.delete(e.id)
        self.emit("library_changed", e.id)
        return deleted
