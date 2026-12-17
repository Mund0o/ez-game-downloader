# EZ Game Downloader — Windows installer (run from the unpacked release folder).
#   powershell -ExecutionPolicy Bypass -File install_windows.ps1
# Installs the app into %LOCALAPPDATA%\Programs\EZGameDownloader, adds Start menu and desktop
# shortcuts, and installs 7-Zip with winget if no RAR extractor (7-Zip/WinRAR) is present.
# NOTE: written for Windows 10/11 but not tested on Windows by the developer.
$ErrorActionPreference = "Stop"
$src = $PSScriptRoot
if (-not (Test-Path (Join-Path $src "ezgd.exe"))) { throw "Run this script from the unpacked EZGameDownloader folder." }

$dest = Join-Path $env:LOCALAPPDATA "Programs\EZGameDownloader"
Write-Host "==> Installing to $dest"
if ((Resolve-Path $src).Path -ne $dest) {
    New-Item -ItemType Directory -Force -Path (Split-Path $dest) | Out-Null
    $id = [guid]::NewGuid().ToString("N")
    $stage = "$dest.new-$id"
    $old = "$dest.previous-$id"
    Copy-Item -LiteralPath $src -Destination $stage -Recurse
    if (-not (Test-Path "$stage\_internal\python312.dll")) { throw "Incomplete Windows package." }
    if (Test-Path $dest) {
        if (-not (Test-Path "$dest\ezgd.exe")) { throw "Another folder already exists at $dest." }
        Move-Item -LiteralPath $dest -Destination $old
        Write-Host "Previous installation saved at $old"
    }
    try {
        Move-Item -LiteralPath $stage -Destination $dest
    } catch {
        if ((Test-Path $old) -and -not (Test-Path $dest)) {
            Move-Item -LiteralPath $old -Destination $dest
        }
        throw
    }
}

$shell = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath("Programs"), [Environment]::GetFolderPath("Desktop"))) {
    $lnk = $shell.CreateShortcut((Join-Path $dir "EZ Game Downloader.lnk"))
    $lnk.TargetPath = Join-Path $dest "ezgd.exe"
    $lnk.WorkingDirectory = $dest
    $lnk.Save()
}

$have7z = (Test-Path "$env:ProgramFiles\7-Zip\7z.exe") -or (Test-Path "${env:ProgramFiles(x86)}\7-Zip\7z.exe") -or
          (Test-Path "$env:ProgramFiles\WinRAR\UnRAR.exe")
if (-not $have7z) {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Write-Host "==> Installing 7-Zip (needed for RAR archives)"
        winget install --id 7zip.7zip -e --accept-source-agreements --accept-package-agreements
    } else {
        Write-Warning "Install 7-Zip from https://www.7-zip.org/ — it is needed to extract RAR archives."
    }
}
Write-Host "Done. Start 'EZ Game Downloader' from the Start menu."
