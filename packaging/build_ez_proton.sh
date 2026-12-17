#!/usr/bin/env bash
# Build the same reviewed tool as Settings, as a standalone Steam archive.
set -euo pipefail
archive=${1:-}
if [[ -n "$archive" ]]; then
    archive=$(realpath -e -- "$archive")
fi
cd "$(dirname "$0")/.."
export PYTHONDONTWRITEBYTECODE=1
python_bin=${PYTHON:-.venv/bin/python}
command -v "$python_bin" >/dev/null || python_bin=python3
read -r base url name < <("$python_bin" -c 'from ezgd.platform import ez_proton as ez; print(ez.ARCHIVE, ez.URL, ez.NAME)')
out=${OUTPUT_DIR:-dist}
mkdir -p "$out"
tmp=$(mktemp -d -- "$out/.ez-build-XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
if [[ -z "$archive" ]]; then
    archive="$tmp/$base"
    curl --fail --location --proto '=https' --retry 3 -o "$archive" "$url"
fi
"$python_bin" -m ezgd.platform.ez_proton "$archive" "$tmp"
tar -C "$tmp" --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner -cf - "$name" \
    | gzip -n -6 > "$tmp/$name.tar.gz"
(cd "$tmp" && sha512sum "$name.tar.gz" > "$name.tar.gz.sha512sum")
for file in "$name.tar.gz" "$name.tar.gz.sha512sum"; do
    if ! ln -- "$tmp/$file" "$out/$file" 2>/dev/null && ! cmp -s "$tmp/$file" "$out/$file"; then
        echo "Cannot publish $out/$file. Check permissions or bump the EZ-Proton revision." >&2
        exit 1
    fi
done
(cd "$out" && sha512sum -c "$name.tar.gz.sha512sum")
