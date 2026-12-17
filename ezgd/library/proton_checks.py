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
        if (root and re.fullmatch(r"Proton (?:\d+\.\d+(?:-\d+)?|(?:- )?(?:Experimental|Hotfix))", tool.name)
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
    if root.is_symlink() or not root.is_dir():
        return {}
    return {p.name.lower(): p for p in islice(root.iterdir(), 10000)
            if p.suffix.lower() == ".dll" and not p.is_symlink() and p.is_file()}


def missing_libraries(evidence):
    """Runtime loads (including dialog text) can be absent from every import table."""
    names = re.findall(r"(?im)\b([\w.-]+\.dll)\b[^\n]{0,200}(?:not found|missing|bad exe format)", evidence)
    names += re.findall(
        r"""(?i)\b(?:failed to load|missing|cannot (?:open|load)|could not load|unable to load)\s+(?:(?:library|module)\s+)?(?:L(?="))?['"]?([\w.-]+\.dll)\b""",
        evidence)
    return sorted({name.lower() for name in names if re.fullmatch(r"[\w.-]{1,150}\.dll", name, re.I)})[:64]


def loader_trace(text, names):
    """Keep only module names, search locations and status codes, never paths from the log."""
    rows = []
    wanted = set(names)
    if not wanted:
        return rows
    for line in text[-1536 * 1024:].splitlines():
        if not re.search(r"(?i):(?:file|module|loaddll):", line):
            continue
        low = line[:2048].lower()
        for dll in re.findall(r"[\w.-]{1,150}\.dll\b", low):
            if dll not in wanted:
                continue
            status = re.search(r"status[ =:]+(c[0-9a-f]{7})", low)
            location = next((k for k in ("system32", "syswow64", "drive_c", "windows") if k in low), "other")
            event = "loaded" if ":loaddll:" in low and "loaded " in low else "lookup"
            row = dict(dll=dll, location=location, event=event, status=status[1] if status else "")
            if row not in rows:
                rows.append(row)
            if len(rows) >= 32:
                return rows
    return rows


def dependency_chains(candidate, bits, local, system, inventory, cancel):
    """Walk regular imports of runtime-loaded plugins, bounding cycles, fan-out and disk reads."""
    queue = [(candidate, [candidate.name.lower()])]
    seen, issues, folders = set(), [], {}
    while queue and len(seen) < 48 and len(issues) < 16:
        trial_lab.check_cancel(cancel)
        path, route = queue.pop(0)
        if path in seen or path.is_symlink():
            continue
        seen.add(path)
        image = pe.read_pe(path)
        if not image:
            continue
        if image.bits != bits:
            issues.append(dict(chain=route, issue="architecture mismatch"))
            continue
        if path.parent not in folders:
            folders[path.parent] = _images(path.parent)
        for dep in image.imports[:128]:
            if not re.fullmatch(r"[\w.-]{1,150}\.dll", dep) or dep.startswith(("api-ms-", "ext-ms-")):
                continue
            child = folders[path.parent].get(dep) or local.get(dep)
            if child:
                if len(route) < 10 and len(queue) < 64 and child not in seen:
                    queue.append((child, route + [dep]))
            elif dep not in system and not any(dep in dlls for dlls in inventory.values()):
                issues.append(dict(chain=route + [dep], issue="provider not located"))
                if len(issues) >= 16:
                    break
    return issues


def load_report(entry, prefix, tools, evidence, cancel=None):
    """Use only directory inventories. Untrusted log strings never become paths or commands."""
    names = missing_libraries(evidence)
    if not names:
        return []
    exe = Path(entry.executable)
    main = pe.read_pe(exe)
    if not main:
        return []
    bits = main.bits
    windows = (prefix / "pfx" if (prefix / "pfx").is_dir() else prefix) / "drive_c/windows"
    local = _images(exe.parent)
    system = _images(windows / ("syswow64" if bits == 32 else "system32"))
    inventory = {t.name: diagnose.proton_dlls(t.path, bits) for t in tools}
    # A runtime-loaded library may live in a plugin directory, or be present but
    # unable to load one of its own imports. Inspect headers without loading code.
    elsewhere = {}
    try:
        root = trial_lab.root_of(entry)
    except ValueError:
        root = None
    if root and any(name not in local for name in names):
        remaining = trial_lab.MAX_FILES
        for folder, dirs, files in os.walk(root, followlinks=False):
            trial_lab.check_cancel(cancel)
            remaining -= len(files) + len(dirs)
            if remaining < 0:
                break
            for filename in files:
                key = filename.lower()
                if key in names and key not in local and key not in elsewhere:
                    path = Path(folder) / filename
                    if path.is_file() and not path.is_symlink():
                        elsewhere[key] = path
    result = []
    for name in names:
        trial_lab.check_cancel(cancel)
        matches = [key for key, dlls in inventory.items() if name in dlls]
        candidate = local.get(name) or elsewhere.get(name) or system.get(name)
        info = pe.read_pe(candidate) if candidate else None
        chains = dependency_chains(candidate, bits, local, system, inventory, cancel) if info else []
        unresolved = list(dict.fromkeys(row["chain"][-1] for row in chains if row["issue"] == "provider not located"))
        result.append(dict(dll=name, bits=bits, game=name in local, prefix=name in system,
                           elsewhere=name in elsewhere, found_bits=info.bits if info else None,
                           dependencies=unresolved[:8], chains=chains, runners=matches, runtime=bool(diagnose._runtime_for(name))))
    return result


def load_reason(rows):
    if not rows:
        return ""
    row = rows[0]
    text = f"The game reported a load failure for {row['dll']} ({row['bits']}-bit game). "
    if row["found_bits"] and row["found_bits"] != row["bits"]:
        return text + f"The copy found is {row['found_bits']}-bit. Check the matching runtime and executable."
    if row["dependencies"]:
        return text + "The file exists, but these required imports were not located: " + ", ".join(row["dependencies"]) + "."
    if row["elsewhere"]:
        return text + "A copy exists elsewhere in the installation. Check the launch target and its DLL search path."
    if row["game"] or row["prefix"]:
        return text + "The file is present. Check its architecture and dependent libraries."
    if row["runners"]:
        return text + "A matching filename was found in " + ", ".join(row["runners"][:3]) + "."
    if row["dll"] in row.get("steam_matches", ()):
        return text + "Steam has a matching filename in its own environment. Its compatibility remains unverified."
    return text + ("No copy was found beside the executable, in its Windows system folder or in the checked "
                   "Proton builds. Verify the game's files and required runtime with its official installer.")


def scan(entry, prefix, tool, evidence):
    """Compare reachable named imports to same-architecture providers. Delay imports are optional."""
    executable = Path(entry.executable)
    local = _images(executable.parent)
    providers, cache, missing, gaps = {}, {}, {}, []
    dependencies, seen = [], set()
    queue = [(executable, [executable.name], None)]
    logged_missing = set(missing_libraries(evidence))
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
            if runtime and runtime[0] and runtime[0] != "dotnet48" and (logged or (not available and dll in info.imports)):
                missing[(runtime[0], bits, dll)] = runtime[1]
            if available and available.exports is not None:
                for function in sorted(info.functions.get(dll, set()) - available.exports)[:16]:
                    gaps.append({"dll": dll, "function": function, "bits": bits, "optional": dll not in info.imports})
    # LoadLibrary failures need not occur in the static import table.
    main = pe.read_pe(executable) if logged_missing else None
    if main:
        for dll in sorted(logged_missing)[:64]:
            if not any(row["chain"][-1] == dll for row in dependencies):
                dependencies.insert(0, dict(chain=[executable.name, dll], issue="runtime load failure",
                                            required=main.bits))
            runtime = diagnose._runtime_for(dll)
            if runtime and runtime[0] and runtime[0] != "dotnet48":
                missing.setdefault((runtime[0], main.bits, dll), runtime[1])
    requirements = [dict(verb=v, bits=b, dll=d, component=title) for (v, b, d), title in missing.items()]
    return {"dependencies": dependencies[:128], "runtime": requirements, "api_gaps": gaps[:64],
            "unimplemented": re.findall(r"(?i)unimplemented function ([\w.!@?$-]{1,224})", evidence)[:20]}


def runtimes(report):
    rows = [row for row in report["runtime"] if row.get("verb")]
    verbs = list(dict.fromkeys(r["verb"] for r in rows))
    if verbs:
        return dict(label="Test missing runtimes " + ", ".join(sorted({f"{r['verb']} ({r['bits']}-bit)" for r in rows})),
                    overrides={"winetricks": verbs})


_STUB = re.compile(r"(?i)\bunimplemented function\s+([\w-]{1,96})(?:\.dll)?[.!]([\w@?$]{1,128})")


def stubs(text):
    return {dll.lower() + ".dll!" + fn for dll, fn in _STUB.findall(text)}


def compare_builds(entry, report, tools, cancel):
    """Exports guide tests only. A Wine stub can export a name and still fail at runtime."""
    executable = pe.read_pe(Path(entry.executable))
    needed = {(r["dll"].lower(), r["function"], r["bits"]) for r in report.get("api_gaps", [])
              if not r["optional"] and re.fullmatch(r"[\w.-]+\.dll", r["dll"], re.I)}
    if executable:
        for token in report.get("unimplemented", []):
            for symbol in stubs("unimplemented function " + token):
                dll, name = symbol.split("!")
                needed.add((dll, name, executable.bits))
    if not needed:
        return {}
    results = {}
    for tool in tools:
        if tool.name in results:
            continue
        cache = {}
        row = dict(exported=[], absent=[], unknown=[])
        for dll, symbol, bits in sorted(needed)[:64]:
            trial_lab.check_cancel(cancel)
            arch = "x86_64-windows" if bits == 64 else "i386-windows"
            if (dll, bits) not in cache:
                exports = None
                for folder in ("lib64", "lib"):
                    file = tool.path / "files" / folder / "wine" / arch / dll
                    if file.is_file():
                        info = pe.read_pe(file, symbols=True)
                        if info and info.bits == bits and info.exports is not None:
                            exports = info.exports
                            break
                cache[dll, bits] = exports
            names = cache[dll, bits]
            kind = "unknown" if names is None else "exported" if symbol in names else "absent"
            row[kind].append(f"{dll}!{symbol} ({bits}-bit)")
        results[tool.name] = row
    return results


def api_score(candidate, matrix):
    row = matrix.get(candidate["overrides"].get("proton_version"))
    if row is None:
        return 0
    return len(row["exported"]) - 2 * len(row["absent"])


def fallbacks(entry, text):
    """Offer an alternate API only for a renderer or runtime implicated in the failure."""
    from ezgd.library import fixgen, advisor
    choices = []
    args = entry.launch_args or ""
    engine = diagnose.engine_of(Path(entry.executable))
    def env(label, key, value):
        if key + "=" not in args:
            choices.append(dict(label=label, overrides=dict(launch_args=fixgen.with_env(args, {key: value}))))
    def flags(label, value):
        if value.split()[0] not in args:
            choices.append(dict(label=label, overrides=dict(launch_args=advisor.with_game_args(args, value))))
    if re.search(r"(?i)d3d12|vkd3d", text) and not re.search(r"(?i)-dx\d|-d3d\d|-force-|-vulkan", args):
        if engine in ("Unity", "Unreal Engine"):
            flags("Avoid the failing D3D12 path", "-force-d3d11" if engine == "Unity" else "-dx11")
    if re.search(r"(?i)d3d(?:9|10|11)|dxgi|dxvk", text):
        env("Compare WineD3D with DXVK", "PROTON_USE_WINED3D", "1")
        if re.search(r"(?i)d3d9", text) and re.search(r"(?i)d3d11", text):
            env("Test the game's older Direct3D path", "PROTON_NO_D3D11", "1")
    if re.search(r"(?i)mfplat|mfreadwrite|quartz\.dll|medi[a_]foundation|video decoder", text):
        if engine == "Source":
            flags("Skip the Source intro video", "-novid")
        if "quartz" in text.lower():
            choices.append(dict(label="Test DirectShow playback components",
                                overrides={"winetricks": ["quartz", "devenum"]}))
    if re.search(r"(?i)hdr|pq_eotf|color_space.*(?:failed|unsupported)", text):
        env("Test SDR presentation", "DXVK_HDR", "0")
    if re.search(r"(?i)(?:refresh rate|display frequency|mode switch).*(?:fail|invalid|unsupported)", text):
        if engine == "Source":
            flags("Test a 60 Hz display mode", "-refresh 60")
        elif engine == "Unity":
            flags("Test windowed presentation", "-screen-fullscreen 0")
    if re.search(r"(?i)(?:pipeline|shader).{0,48}(?:cache|corrupt|invalid)", text):
        env("Test without DXVK shader caching", "DXVK_SHADER_CACHE", "0")
        env("Test without the vkd3d shader cache", "VKD3D_SHADER_CACHE_PATH", "0")
    return choices


def proposals(report, blockers):
    """Review notes only. A missing import may reflect local DLL shadowing, not a Wine defect."""
    from ezgd.library.repair_research import AUDIO
    modules = {"xinput1_4", "xinput1_3", "mf", "mfplat", "mfreadwrite", "quartz", "d3d9", "d3d11",
               "dxgi", "d3d12", "kernel32", "kernelbase", "user32", "ntdll", "xaudio2_7", "xaudio2_9"}
    symbols = {s: "runtime stub" for s in sorted(blockers)}
    for gap in report.get("api_gaps", []):
        if gap.get("optional") is False and gap.get("bits") in (32, 64):
            symbols.setdefault(gap["dll"].lower() + "!" + gap["function"], f'{gap["bits"]}-bit export missing')
    proposals = []
    for symbol, evidence in symbols.items():
        match = re.fullmatch(r"([a-z0-9_]+)\.dll!([A-Za-z_][A-Za-z0-9_]{1,78})", symbol)
        if not match or match[1] not in modules:
            continue
        module, api = match.groups()
        spec = f"dlls/{module}/{module}.spec"
        change = f"Check the loaded provider, then verify the {api} export and forwarding target in {spec}."
        test = "Reproduce with the same architecture on GE and EZ-Proton before changing Wine."
        if symbol == AUDIO:
            change = ("Compare the loaded DLL against the EZ-Proton audio patch. Check ordinal 10 in "
                      "dlls/xinput1_4/xinput1_4.spec and the implementation in dlls/xinput1_3/main.c.")
            test = "Cover disconnected slots, invalid counts and empty endpoints on both architectures."
        elif module in ("d3d9", "d3d11", "d3d12", "dxgi"):
            provider = "vkd3d-proton" if module == "d3d12" else "DXVK"
            change += f" Compare the {provider} export table to the Wine provider."
            test += " Compare device creation and presentation with the same driver."
        elif module in ("mf", "mfplat", "mfreadwrite", "quartz"):
            test += " Compare startup, sample delivery and end-of-stream with an unprotected local clip."
        proposals.append(dict(symbol=symbol, evidence=evidence, change=change, test=test, review_only=True))
        if len(proposals) == 3:
            break
    return proposals
