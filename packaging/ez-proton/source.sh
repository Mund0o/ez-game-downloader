#!/usr/bin/env bash
# Build from pinned source. The upstream preparation resets its own checkouts,
# so it must only ever run in a new, isolated directory.
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
mode=${1:-full}
export PYTHONPATH="$root" PYTHONDONTWRITEBYTECODE=1
python_bin=${PYTHON:-python3}
read -r tag name commit < <("$python_bin" -c 'from ezgd.platform import ez_proton as e; print(e.BASE,e.NAME,e.SOURCE)')
case "$mode" in
    full)
        if ! command -v podman >/dev/null && ! command -v docker >/dev/null; then
            echo "The GE SDK requires Podman or Docker. Use the xinput target for host compilation." >&2
            exit 2
        fi
        command -v rsync >/dev/null || { echo "Full builds require rsync" >&2; exit 2; }
        ;;
    xinput) ;;
    *) echo "usage: $0 [full|xinput]" >&2; exit 2;;
esac
out=${OUTPUT_DIR:-"$root/dist"}
mkdir -p "$out"
work=$(mktemp -d "$(realpath "$out")/ez-source-XXXXXXXX")
echo "Sources, logs and output in $work"
cd "$work"
git clone --depth 1 --branch "$tag" https://github.com/GloriousEggroll/proton-ge-custom.git ge
cd ge
[[ $(git rev-parse HEAD) == "$commit" ]]
if [[ $mode == full ]]; then
    git submodule update --init --recursive --jobs 4
else
    git submodule update --init --depth 1 wine wine-staging
fi
# GE reverts this commit and needs its parent during Wine preparation.
git -C wine fetch --depth=2 origin e813ca5771658b00875924ab88d525322e50d39f
prep=patches/protonprep-valve-staging.sh
if [[ $mode == xinput ]]; then
    # Run exactly GE's helper definitions, wineopenxr and Wine sections.
    echo "0fa20a670cfc76bcc842181b4d2304fb9a1085d688a8a2cc8f6c6454fba36ccc  $prep" | sha256sum -c -
    sed -n '1,14p;80,85p;131,1177p' "$prep" > ../wineprep.sh
    prep=../wineprep.sh
fi
bash -e "$prep" >../prepare.log 2>&1 || { tail -30 ../prepare.log; exit 1; }
if grep -E 'FAILED at|saving rejects|^error:|^fatal:' ../prepare.log; then exit 1; fi
git -C wine apply "$root/ezgd/resources/proton/wine-xinput-audio.patch"
mkdir ../build
if [[ $mode == xinput ]]; then
    cd wine
    XDG_CACHE_HOME="$work" dlls/winevulkan/make_vulkan -x vk.xml -X video.xml
    tools/make_specfiles
    cd ../../build
    ../ge/wine/configure --enable-archs=i386,x86_64 --without-x --without-wayland
    make -j"${JOBS:-8}" dlls/xinput1_4/{x86_64,i386}-windows/xinput1_4.dll
    for arch in x86_64 i386; do
        dll=dlls/xinput1_4/$arch-windows/xinput1_4.dll
        llvm-strip --strip-debug "$dll"
        gzip -9n < "$dll" > "$work/$arch.dll.gz"
    done
    sha256sum "$work"/*.dll.gz
    "$root/packaging/ez-proton/probes.sh" "$work/build" "$work/ge/wine"
else
    cd ../build
    ../ge/configure.sh --build-name="$name"
    make -j"${JOBS:-8}" INTERNAL_TOOL_NAME="$name" redist >../build.log 2>&1
    "$python_bin" -c 'from pathlib import Path; from ezgd.platform import ez_proton as e; e.finish(Path(e.NAME), native=True)'
    tar -czf "$name.tar.gz" "$name"
    sha512sum "$name.tar.gz" > "$name.sha512sum"
    sha256sum "$name.tar.gz" "$name.sha512sum" > SHA256SUMS
fi
