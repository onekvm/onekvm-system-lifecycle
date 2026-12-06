#!/bin/sh
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# Hooks run in order; a failed firmware step must stop the EDID step.
export ONEKVM_CAPTURE_CHIP_INIT_DIR=$work/hooks
export CAPTURE_INIT_TEST_LOG=$work/log
mkdir "$work/hooks"
printf '#!/bin/sh\necho firmware >>"$CAPTURE_INIT_TEST_LOG"\nexit 1\n' >"$work/hooks/10-firmware"
printf '#!/bin/sh\necho edid >>"$CAPTURE_INIT_TEST_LOG"\n' >"$work/hooks/20-edid"
chmod +x "$work/hooks/10-firmware" "$work/hooks/20-edid"
if "$root/onekvm-capture-chip-init"; then
    echo "failed firmware hook was accepted" >&2; exit 1
fi
test "$(cat "$work/log")" = firmware
printf '#!/bin/sh\necho firmware >>"$CAPTURE_INIT_TEST_LOG"\n' >"$work/hooks/10-firmware"
: >"$work/log"
"$root/onekvm-capture-chip-init"
test "$(cat "$work/log")" = "$(printf 'firmware\nedid')"
# The condition passes unless the Core process exists, without running hooks.
export ONEKVM_PROC_DIR=$work/proc
mkdir -p "$work/proc/1" "$work/proc/self-gone"
echo systemd >"$work/proc/1/comm"
: >"$work/log"
"$root/onekvm-capture-chip-init" --condition
mkdir "$work/proc/635"
echo onekvm-server >"$work/proc/635/comm"
if "$root/onekvm-capture-chip-init" --condition; then
    echo "condition passed while Core was running" >&2; exit 1
fi
test ! -s "$work/log"
echo "capture chip initialization tests passed"
