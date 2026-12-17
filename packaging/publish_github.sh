#!/usr/bin/env bash
# Publish Linux, optionally alongside the matching Windows builds (--windows after owner/repo)
# (Settings → App updates). Needs the GitHub CLI (`gh auth login` once).
#   packaging/build_linux.sh && packaging/publish_github.sh owner/repo
# The release is tagged v<version> from ezgd/__init__.py; bump the version before every release.
set -euo pipefail
cd "$(dirname "$0")/.."
repo="${1:?usage: packaging/publish_github.sh owner/repo [--windows]}"
if [[ $# -gt 2 || ($# -eq 2 && $2 != --windows) ]]; then
    echo "Usage: packaging/publish_github.sh owner/repo [--windows]" >&2
    exit 1
fi
version=$(.venv/bin/python -c 'import ezgd; print(ezgd.__version__)')
tarball=dist/EZGameDownloader-linux-x86_64.tar.gz
[ -f "$tarball" ] || { echo "Build first: packaging/build_linux.sh" >&2; exit 1; }
built=$(tar -xzOf "$tarball" EZGameDownloader/ezgd >/dev/null 2>&1 && echo ok || true)
[ -n "$built" ] || { echo "$tarball does not contain EZGameDownloader/ezgd" >&2; exit 1; }
files=("$tarball")
if [[ ${2:-} == --windows ]]; then
    # Require both packages from this version. Never include stale artifacts just because they exist.
    .venv/bin/python packaging/windows_manifest.py verify dist
    files+=(dist/EZGameDownloader-windows-x64.exe dist/EZGameDownloader-windows-x64.zip)
fi
# Replay previous diagnostic failures before signing a release.
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_diagnosis_replay.py tests/test_repair_decisions.py tests/test_game_recovery.py tests/test_script_repair.py tests/test_super_deep.py tests/test_advanced.py tests/test_super_deep_cases.py tests/test_brain.py tests/test_crowd.py tests/test_ez_proton.py tests/test_ez_compatibility.py tests/test_game_profiles.py tests/test_deep_history.py
assets=()
: >dist/SHA256SUMS
for file in "${files[@]}"; do
    (cd dist && sha256sum "${file#dist/}" >> SHA256SUMS)
    .venv/bin/python packaging/sign_release.py "$file" "$version" >/dev/null
    assets+=("$file" "$file.sig")
done
if gh release view "v$version" --repo "$repo" >/dev/null 2>&1; then
    echo "Release v$version already exists on $repo — bump __version__ in ezgd/__init__.py first." >&2
    exit 2
fi
gh release create "v$version" "${assets[@]}" dist/SHA256SUMS --repo "$repo" \
    --title "EZ Game Downloader $version" --notes "${NOTES:-EZ Game Downloader $version}"
echo "Published v$version to https://github.com/$repo/releases"
