"""Linux-only, networkless replays for generated source edits. No unsandboxed fallback."""
from __future__ import annotations

import os
from pathlib import Path
import re
import selectors
import subprocess
import sys
import time

from ezgd.library import anticheat, script_repair as sr, source_trace, trial_lab

MENU = re.compile(r"(?im)^[ \t]*(?:\[info\][ \t]*)?main[ _]menu (?:ready|loaded|shown)[ \t]*\r?\n")
FAULT = re.compile(r"(?i)traceback \(most recent call last\)|fatal error|unhandled exception|segmentation fault"
                   r"|\b(?:\w*(?:Error|Exception)|SystemExit|KeyboardInterrupt):")
TOOLS = ("/usr/bin/bwrap", "/usr/bin/prlimit")

# The Steam relay can wait for a desktop or swallow the child's output. Initialize
# a private prefix first, then let Proton launch the executable there directly.
# Only this fixed bootstrap runs under isolated Python. Paths stay argv elements.
PROTON_BOOTSTRAP = """
import os
import subprocess
import sys
runner = "/runner/proton"
subprocess.run([runner, "getcompatpath", "/game"], stdout=subprocess.DEVNULL, check=True)
os.execv(runner, [runner, "runinprefix", sys.argv[1]])
"""


def available():
    return sys.platform == "linux" and all(os.access(path, os.X_OK) for path in TOOLS)


def command(trial, runner=None):
    root = trial_lab.root_of(trial)
    exe = Path("/game") / Path(trial.executable).relative_to(root)
    if not available():
        raise ValueError("Code isolation is unavailable.")
    argv = [TOOLS[1], "--core=0", "--cpu=40", "--as=4294967296", "--fsize=67108864", "--nofile=512", "--", TOOLS[0],
            "--unshare-user", "--unshare-all", "--disable-userns", "--new-session", "--die-with-parent",
            "--cap-drop", "ALL", "--clearenv", "--dev", "/dev", "--proc", "/proc",
            "--size", "536870912", "--tmpfs", "/tmp", "--dir", "/tmp/home", "--dir", "/tmp/runtime",
            "--dir", "/tmp/steam", "--dir", "/tmp/compat", "--ro-bind", str(root), "/game",
            "--chdir", str(exe.parent)]
    for path in ("/usr/bin", "/usr/lib", "/usr/share", "/usr/lib64", "/usr/lib32", "/etc/fonts", "/etc/ld.so.cache"):
        if Path(path).exists():
            argv.extend(["--ro-bind", path, path])
    for link in ("bin", "lib", "lib64", "lib32"):
        if Path("/" + link).exists():
            argv.extend(["--symlink", "usr/" + link, "/" + link])
    env = dict(PATH="/usr/bin:/bin", HOME="/tmp/home", LANG="C.UTF-8", XDG_RUNTIME_DIR="/tmp/runtime",
               PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", PYTHONUNBUFFERED="1",
               SDL_AUDIODRIVER="dummy", SDL_VIDEODRIVER="dummy")
    target = [str(exe)]
    if exe.suffix.lower() == ".exe":
        if not runner or not (runner.path / "proton").is_file():
            raise ValueError("No verified runner for an isolated launch.")
        argv.extend(["--ro-bind", str(runner.path), "/runner"])
        env.update(STEAM_COMPAT_DATA_PATH="/tmp/compat", STEAM_COMPAT_CLIENT_INSTALL_PATH="/tmp/steam",
                   PROTON_NO_STEAM="1", PROTONFIXES_DISABLE="1")
        target = ["/usr/bin/python3", "-I", "-S", "-c", PROTON_BOOTSTRAP, str(exe)]
    elif exe.suffix.lower() in (".py", ".pyw"):
        target = ["/usr/bin/python3", str(exe)]
    elif not os.access(trial.executable, os.X_OK):
        raise ValueError("The test needs a direct launcher.")
    for key, value in env.items():
        argv.extend(["--setenv", key, value])
    return argv + ["--", *target]


def execute(trial, runner, deadline, cancel):
    argv = command(trial, runner)
    output = bytearray()
    menu = None
    failed_exit = False
    deadline = min(time.monotonic() + 45, deadline)
    trial_lab.check_cancel(cancel)
    if time.monotonic() >= deadline:
        return "timeout", ""
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          cwd="/", env={"PATH": "/usr/bin:/bin"}, close_fds=True) as proc:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while time.monotonic() < deadline:
                    trial_lab.check_cancel(cancel)
                    if selector.select(.1):
                        chunk = os.read(proc.stdout.fileno(), 16384)
                        if not chunk:
                            # EOF alone could just mean the game closed its log stream.
                            try:
                                failed_exit = proc.wait(timeout=.25) != 0
                            except subprocess.TimeoutExpired:
                                pass
                            break
                        output.extend(chunk)
                        if len(output) > 256000:
                            return "excess output", ""
                        if menu is None and b"\n" in chunk:
                            start = output.rfind(b"\n", 0, len(output) - len(chunk)) + 1
                            if MENU.search(output[start:].decode(errors="replace")):
                                menu = time.monotonic()
                    if menu is not None and time.monotonic() - menu >= 1 and proc.poll() is None:
                        text = output.decode(errors="replace")
                        if not FAULT.search(text) and not anticheat.mentioned(text):
                            return "menu", ""
                        break
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
    text = output.decode(errors="replace")
    if anticheat.mentioned(text):
        return "protected", ""
    if not failed_exit or menu is not None:
        return "inconclusive", text
    return "no verified menu", text


def replay(entry, scratch, trace, patch, runner, deadline, cancel, binary):
    """Reproduce the same traceback before testing the changed copy under identical restrictions."""
    trial_lab.check_cancel(cancel)
    with trial_lab.installation(entry, scratch, cancel, patches=[patch] if patch else [],
                                reject_name=anticheat.mentioned) as trial:
        if trial_lab.digest(Path(trial.executable), cancel) != binary:
            return "launcher changed"
        for frame in trace.frames:
            raw, _ = source_trace.read_module(trial, frame.name)
            expected = (sr._hash(patch.after) if patch and patch.name == frame.name
                        else frame.source_hash)
            if sr._hash(raw) != expected:
                return "source changed"
        status, text = execute(trial, runner, deadline, cancel)
        if status != "no verified menu":
            return status
        if text.count("Traceback (most recent call last):") != 1:
            return "ambiguous failure"
        directory = (Path("/game") / Path(trial.executable).parent.relative_to(trial.install_path)).as_posix()
        for prefix in (directory + "/", "Z:" + directory + "/", ("Z:" + directory + "/").replace("/", "\\")):
            text = text.replace('File "' + prefix, 'File "')
        seen = source_trace.trace(trial, {"text": text})
        if seen and not patch and seen.key == trace.key:
            return "reproduced"
        if seen:
            if (seen.error, seen.leaf.name, seen.leaf.number) == (trace.error, trace.leaf.name, trace.leaf.number):
                return "repeated " + seen.error
            return "new " + seen.error
        return status
