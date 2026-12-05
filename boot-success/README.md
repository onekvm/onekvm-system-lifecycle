# Boot success

The initramfs counts every boot in `/boot/boot_retry_time.txt`, and enough
uncleared boots enter Recovery. `onekvm-boot-success.timer` starts two minutes
after `multi-user.target`; `clear-boot-retry` then deletes the counter, but only
while `/boot` is mounted and `onekvm.service` is active. The timer does not run
in Recovery or on NFS roots (`onekvm.nfsroot=1`).

These units do not need RAUC. On A/B machines the
[slot health](../rauc-health/README.md) package adds drop-ins: the timer waits
for slot health, and the counter stays while slot health is not active.

Run `sh test-boot-success.sh` after a change.
