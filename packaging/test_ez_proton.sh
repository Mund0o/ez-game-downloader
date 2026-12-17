#!/usr/bin/env bash
# Smoke-test the extracted Linux runner with Wine's cmd.exe and a disposable prefix.
set -euo pipefail
tool=$(realpath -e -- "$1")
[[ -x "$tool/proton" && -f "$tool/ez-proton.json" ]]
lib_args=()
for dir in /bin /lib /lib64; do
    if [[ -L "$dir" ]]; then
        lib_args+=(--symlink "$(readlink "$dir")" "$dir")
    elif [[ -d "$dir" ]]; then
        lib_args+=(--ro-bind "$dir" "$dir")
    fi
done
timeout -k 5 120 bwrap --unshare-all --die-with-parent \
    --ro-bind /usr /usr "${lib_args[@]}" --ro-bind /etc /etc --dev /dev --proc /proc \
    --tmpfs /tmp --dir /tmp/home --dir /tmp/rt --dir /tmp/logs --dir /tmp/pfx --dir /tmp/steam \
    --ro-bind "$tool" /tool --chdir /tmp/home --clearenv --setenv PATH /usr/bin:/bin \
    --setenv HOME /tmp/home --setenv LANG C.UTF-8 --setenv XDG_RUNTIME_DIR /tmp/rt \
    --setenv PYTHONDONTWRITEBYTECODE 1 --setenv STEAM_COMPAT_DATA_PATH /tmp/pfx \
    --setenv STEAM_COMPAT_CLIENT_INSTALL_PATH /tmp/steam --setenv STEAM_COMPAT_INSTALL_PATH /tmp/home \
    --setenv PROTON_LOG_DIR /tmp/logs --setenv PROTON_LOG 1 --setenv PROTONFIXES_DISABLE 1 \
    bash -eu <<'CHECK'
chmod 700 /tmp/rt
probe() {
    /tool/proton waitforexitandrun cmd.exe /d /c 'set > Z:\tmp\env.txt'
}
export UMU_ID=1702330
probe
grep -a '^PROTON_STEAM_INPUT_XBOX_PROMPTS=1' /tmp/env.txt
if grep -aiE '^Steam(Game|App)Id=' /tmp/env.txt; then exit 1; fi
grep '^Build: EZ-Proton-' /tmp/logs/steam-ez-*.log
export SteamGameId=1018010
probe
grep -a '^PROTON_XINPUT_PERSISTENT_PLAYER1=1' /tmp/env.txt
if grep -a '^PROTON_STEAM_INPUT_XBOX_PROMPTS=1' /tmp/env.txt; then exit 1; fi
grep '^Build: EZ-Proton-' /tmp/logs/steam-1018010.log
CHECK
