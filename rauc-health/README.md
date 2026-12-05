# A/B slot health

These units confirm a slot after an A/B boot or reject it. They run only when
the kernel command line names `rauc.slot=A` or `rauc.slot=B`, and not in
recovery. Slot health also skips NFS roots.

| Unit | What it does |
| --- | --- |
| `onekvm-rauc-health.service` | `check-slot-health` checks that the boot, root and module build IDs match, `/boot` is mounted and the root is read-only SquashFS or EROFS. It then waits up to 5 s for `onekvm.service`, marks the slot good, caches `rauc status` in `/run/onekvm/rauc-status.json` and stops `rauc.service`. |
| `onekvm-rauc-failure.service` | Runs when the health check fails. `handle-slot-failure` marks the booted slot bad and reboots. If marking fails, the system keeps running. |
| `onekvm-boot-success.*.d/50-rauc-health.conf` | Drop-ins for the [boot success](../boot-success/README.md) units: the attempt counter is cleared only after slot health, and only while it is active. |

Boards that must load drivers before the health check order the unit with a
drop-in in their own layer.

Read-only update status requests use the cached status. Updates and slot
switches invalidate it and start RAUC on demand.

`../boot-success/test-boot-success.sh` checks that the attempt counter survives
while any of those conditions is false.
