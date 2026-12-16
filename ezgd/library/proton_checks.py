"""Offline evidence for runner selection. No DLLs are loaded by the scanner."""
from __future__ import annotations

import os
import re
from itertools import islice
from pathlib import Path

from ezgd.library import diagnose, repair_state, trial_lab
from ezgd.platform import pe, steam


def logging_env(directory):
    return {"DXVK_LOG_PATH": str(directory), "DXVK_LOG_LEVEL": "info",
            "VKD3D_LOG_FILE": str(directory / "vkd3d.log"), "VKD3D_DEBUG": "info"}


def graphics_logs(directory):
    chunks = []
    if directory.is_symlink() or not directory.is_dir():
        return ""
    for path in islice(directory.iterdir(), 32):
        try:
            if path.suffix.lower() != ".log" or path.is_symlink() or not path.is_file():
                continue
            with path.open("rb") as f:
                f.seek(max(0, f.seek(0, 2) - 24000))
                chunks.append(f.read(24000).decode(errors="replace"))
        except OSError:
            continue
    return "\n".join(chunks)[-96000:]


def fingerprint(tool, cancel=None, *, base=None):
    """Pin a custom distribution's contents, including the location of internal links."""
    root = tool.path.resolve()
    rows = []
    if tool.path.is_symlink() or not tool.script.is_file():
        raise ValueError("Invalid custom Proton directory")
    def fail(error):
        raise error
    for parent, dirs, files in os.walk(root, onerror=fail):
        for name in dirs + files:
            trial_lab.check_cancel(cancel)
            path = Path(parent) / name
            if path.is_symlink():
                resolved = path.resolve(strict=True)
                if not resolved.is_relative_to(root) and (not base or not resolved.is_relative_to(base.resolve())):
                    raise ValueError("External Proton link")
                content = "link:" + os.readlink(path)
            elif path.is_dir():
                continue
            elif path.is_file():
                content = trial_lab.digest(path, cancel)
            else:
                raise ValueError("Unexpected Proton file")
            rows.append((str(path.relative_to(root)), content))
            if len(rows) > 100000:
                raise ValueError("Oversized Proton distribution")
    return repair_state.digest(sorted(rows))


def allowed(library, tool, pins, cancel):
    try:
        root = library.steam_root()
        if (root and re.fullmatch(r"Proton (?:\d+\.\d+(?:-\d+)?|Experimental|Hotfix)", tool.name)
                and not tool.path.is_symlink() and not tool.script.is_symlink() and tool.script.is_file()
                and any(tool.path.resolve() == (lib / "steamapps/common").resolve() / tool.name
                        for lib in steam.library_folders(root))):
            return True
        if not pins.get(tool.name):
            return False
        from ezgd.library import dxlayers
        base = dxlayers.base_of(tool.path)
        if base:
            parent = next((p for p in library.protons() if p.path.resolve() == base.resolve()
                           and not dxlayers.base_of(p.path)), None)
            if not parent or not allowed(library, parent, pins, cancel):
                return False
        return fingerprint(tool, cancel, base=base) == pins[tool.name]
    except InterruptedError:
        raise
    except (ValueError, RuntimeError, OSError):
        return False


def _images(root):
    if not root.is_dir():
        return {}
    return {p.name.lower(): p for p in islice(root.iterdir(), 10000)
            if p.suffix.lower() == ".dll" and p.is_file()}


def scan(entry, prefix, tool, evidence):
    """Compare reachable named imports to same-architecture providers. Delay imports are optional."""
    executable = Path(entry.executable)
    local = _images(executable.parent)
    providers, cache, missing, gaps = {}, {}, {}, []
    dependencies, seen = [], set()
    queue = [(executable, [executable.name], None)]
    logged_missing = {name.lower() for name in re.findall(
        r"(?im)\b([\w.-]+\.dll)\b[^\n]{0,200}(?:not found|missing|bad exe format)", evidence)}
    while queue and len(seen) < 32:
        path, route, required = queue.pop(0)
        if path in seen or path.is_symlink():
            continue
        seen.add(path)
        info = pe.read_pe(path, symbols=True)
        if not info or info.machine not in (pe.MACHINE_I386, pe.MACHINE_AMD64):
            continue
        bits = info.bits
        if required and bits != required:
            dependencies.append(dict(chain=route, issue="architecture mismatch", required=required, found=bits))
            continue
        if bits not in providers:
            arch = "x86_64-windows" if bits == 64 else "i386-windows"
            windows = (prefix / "pfx" if (prefix / "pfx").is_dir() else prefix) / "drive_c/windows"
            dirs = [windows / ("syswow64" if bits == 32 else "system32")]
            if tool:
                dirs += [tool.path / "files" / lib / "wine" / arch for lib in ("lib", "lib64")]
            providers[bits] = [_images(d) for d in dirs]
        for dll in dict.fromkeys(info.imports + info.delay_imports):
            if dll in local and dll in info.imports and local[dll] not in seen and len(queue) < 32:
                queue.append((local[dll], route + [dll], bits))
            runtime = diagnose._runtime_for(dll)
            if not re.fullmatch(r"[\w.-]{1,160}", dll):
                continue
            if not runtime and dll not in info.functions and dll not in logged_missing and dll not in local:
                if (dll in info.imports and not dll.startswith(("api-ms-", "ext-ms-"))
                        and not any(dll in folder for folder in providers[bits])):
                    dependencies.append(dict(chain=route + [dll], issue="provider not located", required=bits))
                continue
            available = None
            for directory in [local, *providers[bits]]:
                file = directory.get(dll)
                if not file:
                    continue
                if file not in cache and len(cache) < 128:
                    cache[file] = pe.read_pe(file, symbols=True)
                provider = cache.get(file)
                if provider and provider.machine == info.machine:
                    available = provider
                    break
            logged = dll in logged_missing
            if not available and (logged or dll in info.imports):
                dependencies.append(dict(chain=route + [dll], issue="load failure" if logged else "provider not located",
                                         required=bits))
            if runtime and runtime[0] != "dotnet48" and (logged or (not available and dll in info.imports)):
                missing[(runtime[0], bits, dll)] = runtime[1]
            if available and available.exports is not None:
                for function in sorted(info.functions.get(dll, set()) - available.exports)[:16]:
                    gaps.append({"dll": dll, "function": function, "bits": bits, "optional": dll not in info.imports})
    requirements = [dict(verb=v, bits=b, dll=d, component=title) for (v, b, d), title in missing.items()]
    return {"dependencies": dependencies[:128], "runtime": requirements, "api_gaps": gaps[:64],
            "unimplemented": re.findall(r"(?i)unimplemented function ([\w.@-]{1,128})", evidence)[:20]}


def runtimes(report):
    rows = report["runtime"]
    verbs = list(dict.fromkeys(r["verb"] for r in rows))
    if verbs:
        return dict(label="Test missing runtimes " + ", ".join(sorted({f"{r['verb']} ({r['bits']}-bit)" for r in rows})),
                    overrides={"winetricks": verbs})
