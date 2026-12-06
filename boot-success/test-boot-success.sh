#!/bin/sh
# The attempt counter is cleared only on a good boot; with A/B slots also only
# while slot health is active.
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir "$work/bin" "$work/boot"
cat >"$work/bin/mountpoint" <<'MOCK'
#!/bin/sh
[ "$1" = -q ] && [ "$2" = "$ONEKVM_BOOT_DIR" ] && [ "$TEST_MOUNTED" = yes ]
MOCK
cat >"$work/bin/systemctl" <<'MOCK'
#!/bin/sh
[ "$1:$2" = is-active:--quiet ] || exit 1
case "$3" in
    onekvm.service) [ "$TEST_CORE_ACTIVE" = yes ] ;;
    onekvm-rauc-health.service) [ "$TEST_HEALTH_ACTIVE" = yes ] ;;
    *) exit 1 ;;
esac
MOCK
cat >"$work/bin/sync" <<'MOCK'
#!/bin/sh
echo sync >>"$TEST_SYNC_TRACE"
MOCK
chmod +x "$work/bin/"*
export PATH=$work/bin:$PATH ONEKVM_BOOT_DIR=$work/boot
export TEST_MOUNTED=yes TEST_CORE_ACTIVE=yes TEST_HEALTH_ACTIVE=yes
export TEST_SYNC_TRACE=$work/syncs
counter=$ONEKVM_BOOT_DIR/boot_retry_time.txt
service=$root/boot-success/onekvm-boot-success.service
timer=$root/boot-success/onekvm-boot-success.timer
service_dropin=$root/rauc-health/onekvm-boot-success.service.d/50-rauc-health.conf
timer_dropin=$root/rauc-health/onekvm-boot-success.timer.d/50-rauc-health.conf

# Run the service as systemd would: ExecStartPre= lines of the given drop-ins
# first, then ExecStart=.
run_service() {
    for unit in "$@"; do
        sed -n 's/^ExecStartPre=//p' "$unit" |
            sed "s|^/usr/bin/systemctl |$work/bin/systemctl |"
    done >"$work/pre"
    while read -r command; do
        sh -c "$command" || return 1
    done <"$work/pre"
    sh "$root/boot-success/clear-boot-retry"
}

check() {
    label=$1; shift
    for missing in "$@"; do
        printf '1\n1\n' >"$counter"
        export "$missing=no"
        if run_service $units; then
            echo "$label: cleared attempts while $missing was false" >&2; exit 1
        fi
        [ "$(wc -l <"$counter")" -eq 2 ]
        export "$missing=yes"
    done
    run_service $units
    [ ! -e "$counter" ]
    [ "$(cat "$TEST_SYNC_TRACE")" = sync ]
    rm "$TEST_SYNC_TRACE"
    # No counter: nothing to do, nothing synced.
    run_service $units
    [ ! -e "$TEST_SYNC_TRACE" ]
}

# Without RAUC (no drop-in) slot health does not matter.
units=
TEST_HEALTH_ACTIVE=no check 'without slot health' TEST_MOUNTED TEST_CORE_ACTIVE
# With the rauc-health drop-in it does.
units=$service_dropin
check 'with slot health' TEST_MOUNTED TEST_CORE_ACTIVE TEST_HEALTH_ACTIVE

# A dangling counter link is still removed.
ln -s missing "$counter"
run_service
[ ! -e "$counter" ] && [ ! -L "$counter" ]
rm -f "$TEST_SYNC_TRACE"

has() { grep -qx "$2" "$1" || { echo "$1 lacks: $2" >&2; exit 1; }; }
lacks() { ! grep -q "$2" "$1" || { echo "$1 has: $2" >&2; exit 1; }; }
has "$timer" 'OnActiveSec=2min'
has "$timer" 'After=multi-user.target'
has "$timer" 'WantedBy=multi-user.target'
has "$timer" 'ConditionKernelCommandLine=!onekvm.recovery'
has "$timer" 'ConditionKernelCommandLine=!onekvm_recovery'
# NFS roots never count as a good SD boot.
has "$timer" 'ConditionKernelCommandLine=!onekvm.nfsroot=1'
has "$service" 'ExecStart=/usr/libexec/onekvm/clear-boot-retry'
has "$service_dropin" 'ExecStartPre=/usr/bin/systemctl is-active --quiet onekvm-rauc-health.service'
# The common units work without RAUC.
lacks "$timer" rauc
lacks "$service" rauc
lacks "$root/boot-success/clear-boot-retry" rauc
for dropin in "$service_dropin" "$timer_dropin"; do
    has "$dropin" 'Requires=onekvm-rauc-health.service'
    has "$dropin" 'After=onekvm-rauc-health.service'
done
echo 'boot success tests passed'
