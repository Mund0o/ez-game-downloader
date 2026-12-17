"""Native Windows game evidence. Never run installers or use a URL supplied by a log."""

from __future__ import annotations

import os
import re
from pathlib import Path

from ezgd.library.diagnose import Context, Diagnosis, Finding, Fix, _tail, r_integrity
from ezgd.platform.launcher import LaunchError, parse_launch_options

SUPPORT = {
    "vc": "https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist",
    "directx": "https://www.microsoft.com/en-us/download/details.aspx?id=35",
    "dotnet": "https://dotnet.microsoft.com/en-us/download/dotnet",
}


def game_log(exe: Path, engine: str | None) -> tuple[str, str]:
    """Only read logs belonging to this title, even when another game ran more recently."""
    folder = exe.parent
    project = re.sub(r"-Win(?:32|64)-Shipping$", "", exe.stem, flags=re.I)
    candidates = [folder / "Game.log", folder / "re2_framework_log.txt", folder / f"{project}.log"]
    local = os.getenv("LOCALAPPDATA")
    if engine == "Unreal Engine":
        roots = [folder, folder / project]
        if folder.parent.name.casefold() == "binaries":
            roots.append(folder.parent.parent)
        if local and project not in ("", ".", ".."):
            roots.append(Path(local) / project)
        for root in roots:
            candidates.extend((root / "Saved" / "Logs").glob("*.log"))
    if engine == "Unity" and local:
        info = folder / (exe.stem + "_Data") / "app.info"
        try:
            with info.open("rb") as f:
                company, product = f.read(1024).decode("utf-8-sig").splitlines()[:2]
            if all(re.fullmatch(r'[^\\/:*?"<>|\x00-\x1f]+', s) and s.rstrip(". ") for s in (company, product)):
                candidates.append(Path(local).parent / "LocalLow" / company / product / "Player.log")
        except (OSError, ValueError):
            pass
    if engine == "Godot" and os.getenv("APPDATA"):
        candidates.append(Path(os.environ["APPDATA"]) / "Godot" / "app_userdata" / project / "logs" / "godot.log")
    logs = []
    for path in candidates:
        try:
            if path.is_file() and not any(p.is_symlink() or p.is_junction() for p in (path, *path.parents)):
                logs.append((path.stat().st_mtime, path))
        except OSError:
            continue
    if not logs:
        return "", ""
    newest = max(logs)[1]
    return str(newest), _tail(newest)


def diagnose(c: Context, symptom: str) -> Diagnosis:
    run = c.run
    status = run.exit_code & 0xFFFFFFFF if run.exit_code is not None else None
    code = f"0x{status:08X}" if status else ""
    text = run.text[-200_000:] + "\n" + c.engine_log[-200_000:]
    facts = ["Native Windows"]
    if c.engine:
        facts.append(c.engine)
    arch = "x86" if c.is32 else "x64" if c.is32 is False else ""
    if arch:
        facts.append(arch)
    if code:
        facts.append(code)
    if c.engine_log_name:
        facts.append("Game log read: " + c.engine_log_name)
    findings = r_integrity(c)

    def add(key, title, explanation, proof, fix=None, confidence=0.85):
        findings.append(Finding("windows-" + key, title, explanation, confidence, [proof], fix))

    args = c.entry.launch_args or ""
    if args:
        try:
            opts = parse_launch_options(args, posix=False)
            if (opts.env and all(k.startswith(("PROTON_", "WINE", "DXVK_")) for k in opts.env)
                    and not (opts.pre or opts.post or opts.wrappers or opts.args)):
                raise LaunchError("The saved launch options only configure a Linux compatibility layer.")
        except LaunchError as exc:
            add("args", "Invalid Windows launch options", "Reset the launch options in this app and try again.",
                str(exc), Fix("launch_args", "", "Reset launch options"), 0.96)

    from ezgd.platform.pe import read_pe
    pe = read_pe(c.exe)
    system = os.environ.get("SystemRoot")
    if pe and system and (not run.found or status in (0xC000007B, 0xC0000135)):
        # Restrict lookups to ordinary DLL filenames. Never let PE imports select network paths.
        folder = Path(system) / ("SysWOW64" if pe.bits == 32 else "System32")
        for dll in pe.imports[:256]:
            if not re.fullmatch(r"[a-z0-9_+.-]{1,100}\.dll", dll):
                continue
            local = c.exe.parent / dll
            if local.is_file() and not local.is_symlink() and not local.is_junction():
                info = read_pe(local)
                if info and info.bits != pe.bits:
                    add("architecture", "Wrong DLL architecture", "Verify the game files and check mods for "
                        "the correct architecture.", f"{dll} is {info.bits}-bit, the game is {pe.bits}-bit.")
                    break
            elif not (folder / dll).is_file():
                text += f"\nMissing {dll} in the game and Windows system folders."
    runtime = False
    for key, pattern, name, advice in (
        ("vc", r"(?:msvcp140(?:_\d)?|vcruntime140(?:_\d)?|concrt140)\.dll", "Visual C++",
         f"Repair the Microsoft Visual C++ v14 redistributable matching the game ({arch or 'check its architecture'})."),
        ("directx", r"(?:d3dx(?:9|10|11)_\d+|xinput1_3|xaudio2_7|d3dcompiler_43)\.dll", "legacy DirectX",
         "Install Microsoft's legacy DirectX runtime components."),
        ("dotnet", r"hostfxr\.dll|Microsoft\.WindowsDesktop\.App|You must install or update .NET", ".NET",
         "Check the version requested by the game and install the matching .NET runtime."),
    ):
        for line in text.splitlines():
            match = re.search(pattern, line, re.I)
            if match and re.search(r"missing|not found|cannot find|failed to load|could not|unable to load|"
                                   r"must install|was not found|not installed|no frameworks", line, re.I):
                runtime = True
                add(key, f"Check the {name} runtime", advice + " Use the official Microsoft page.",
                    match.group(), Fix("windows_support", key, "Open Microsoft"))
                break
    if status == 0xC0000135 and not runtime:
        add("dll", "Windows could not find a required DLL", "Verify the installation and check the game's "
            "prerequisites. Avoid downloading individual DLLs.", code)
    if status == 0xC000007B or re.search(r"0xc000007b|\[WinError 193\]", text, re.I):
        add("image", "Windows rejected an executable or DLL", "Check the selected executable, verify game files "
            "and check whether a mod or runtime uses the wrong 32-bit or 64-bit version.", code or "Bad image")
    if status == 0xC0000005:
        add("access", "The game crashed accessing memory", "Verify game files and retry without optional mods "
            "or overlays. This code alone cannot identify the faulty component.", code)
    for key, pattern, title, advice in (
        ("permissions", r"\[WinError 5\]|access is denied|E_ACCESSDENIED",
         "Windows denied access", "Check the game's folder permissions and Windows Security protection history."),
        ("path", r"\[WinError 206\]|filename or extension is too long",
         "The game path is too long", "Reinstall in a shorter local folder and select the new launch file."),
        ("disk", r"\[WinError 112\]|not enough space on the disk|disk full",
         "A drive is full", "Check free space on the game drive and the drive containing your Windows profile."),
        ("busy", r"\[WinError 32\]|being used by another process",
         "A game file is in use", "Close other copies of the game and its launcher, then retry."),
    ):
        if match := re.search(pattern, text, re.I):
            add(key, title, advice, match.group())

    gpu = re.search(r"DXGI_ERROR_DEVICE_(?:HUNG|REMOVED|RESET)|D3D12CreateDevice failed|"
                    r"failed to initialize graphics|0x887a000[567]", text, re.I)
    if gpu or symptom == "black_screen":
        options = {"Unity": ("-force-d3d11", "-screen-fullscreen 0"),
                   "Unreal Engine": ("-dx11", "-windowed")}
        choice = options[c.engine][0 if gpu else 1] if c.engine in options else ""
        fix = Fix("launch_args", choice, "Try " + choice) if choice and not args.strip() else None
        add("graphics", "Check graphics initialization", "Update your graphics driver and check the game's "
            "display settings." + (" This optional launch setting can be removed in Properties." if fix else ""),
            gpu.group() if gpu else "Reported black screen", fix, 0.6 if gpu else 0.4)
    findings.sort(key=lambda f: -f.confidence)
    summary = findings[0].title if findings else (
        "No specific cause found. Check the game log after reproducing the problem." if run.found else
        "Start the game once from the app, then check again for Windows errors.")
    return Diagnosis(summary, findings, facts, {"started": run.started, "exit_code": run.exit_code,
                     "seconds": run.seconds, "diagnostic": run.diagnostic, "description": run.description},
                     False, symptom=symptom)
