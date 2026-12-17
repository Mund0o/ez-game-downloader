#!/usr/bin/env bash
set -euo pipefail
build=$(realpath -e -- "$1")
wine=$(realpath -e -- "$2")
for arch in i386 x86_64; do
    target=$arch
    [[ $arch != i386 ]] || target=i686
    clang --target="$target-windows-gnu" -fuse-ld=lld -nostdlib -fshort-wchar \
        -I"$build/include" -I"$wine/include" -I"$wine/include/msvcrt" \
        -Wl,--entry,"$(if [[ $arch == i386 ]]; then echo _start; else echo start; fi)" \
        "$(dirname "$0")/test-audio.c" "$build/dlls/kernel32/$arch-windows/libkernel32.a" \
        -o "$build/test-$arch.exe"
done
