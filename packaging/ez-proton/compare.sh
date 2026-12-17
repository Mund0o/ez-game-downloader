#!/usr/bin/env bash
# The first runner is the release candidate. Other runners are comparison data.
set -euo pipefail
probes=$1
shift
(( $# >= 2 )) || { echo 'usage: compare.sh probe-directory candidate baseline [baseline...]' >&2; exit 2; }
candidate=$1
status=0
printf 'Runner\tArchitecture\tController audio query\n'
for runner in "$@"; do
    for arch in i386 x86_64; do
        probe="$probes/test-$arch.exe"
        [[ -f "$probe" && -x "$runner/proton" ]] || exit 2
        if "$(dirname "$0")/../test_ez_proton.sh" "$runner" "$probe" >&2; then
            result=passed
        else
            case $? in
                21) result="unimplemented";;
                22|23) result="probe failed";;
                *) result="inconclusive";;
            esac
            if [[ $runner == "$candidate" ]]; then status=1; fi
        fi
        printf '%s\t%s\t%s\n' "$(basename "$runner")" "$arch" "$result"
    done
done
exit "$status"
