# Build a portable Windows EXE and a zipped installation folder.
# Requires 64-bit Python 3.12 (python.org installer or `py -3.12`).
# Usage (PowerShell):  powershell -ExecutionPolicy Bypass -File packaging\build_windows.ps1
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    py -3.12 -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "Could not create a Python 3.12 environment." }
}
function Invoke-BuildPython {
    & .\.venv\Scripts\python.exe @args
    if ($LASTEXITCODE -ne 0) { throw "Build step failed with exit code $LASTEXITCODE." }
}
Invoke-BuildPython -c "import platform,sys; sys.exit(0 if sys.platform == 'win32' and platform.machine() == 'AMD64' and sys.maxsize > 2**32 else 1)"
Invoke-BuildPython -m pip install --upgrade pip
Invoke-BuildPython -m pip install -r requirements-dev.txt

Invoke-BuildPython -m pytest -q tests/test_windows_native.py
Invoke-BuildPython packaging\make_icons.py
Invoke-BuildPython packaging\update_adblock.py   # bundle the newest ad blocklist (never fails the build)
Invoke-BuildPython -m PyInstaller --noconfirm --clean --distpath dist --workpath build packaging\ezgd.spec

Copy-Item packaging\install_windows.ps1 dist\EZGameDownloader\
Compress-Archive -Force -Path dist\EZGameDownloader -DestinationPath dist\EZGameDownloader-windows-x64.zip
Invoke-BuildPython packaging\windows_manifest.py write dist
Write-Host "Built dist\EZGameDownloader-windows-x64.exe and dist\EZGameDownloader-windows-x64.zip"
Write-Host "Note: RAR extraction needs 7-Zip or WinRAR installed (or set the tool path in Settings)."
