#!/bin/sh
# SPDX-License-Identifier: MIT
set -eu
units=$(CDPATH= cd -- "$(dirname -- "$0")/systemd" && pwd)
set -- "$units"/*.service
[ "$#" -eq 3 ]

for stage in early sysinit basic; do
    unit=$units/onekvm-boot-progress-$stage.service
    grep -Fxq "ExecStart=-/usr/sbin/onekvm-boot-splash progress $stage" "$unit"
    grep -Fxq 'ConditionPathExists=/dev/fb0' "$unit"
    grep -Fxq 'Before=onekvm-device-screen-display.service' "$unit"
    grep -Fxq 'DefaultDependencies=no' "$unit"
    grep -Fxq 'Type=oneshot' "$unit"
    grep -Fxq 'RemainAfterExit=yes' "$unit"
    ! grep -q '^Before=.*\.target' "$unit"
done

grep -Fxq 'WantedBy=sysinit.target' "$units/onekvm-boot-progress-early.service"
grep -Fxq 'WantedBy=basic.target' "$units/onekvm-boot-progress-sysinit.service"
grep -Fxq 'WantedBy=multi-user.target' "$units/onekvm-boot-progress-basic.service"
grep -Fxq 'After=sysinit.target onekvm-boot-progress-early.service' \
    "$units/onekvm-boot-progress-sysinit.service"
grep -Fxq 'After=basic.target onekvm-boot-progress-sysinit.service' \
    "$units/onekvm-boot-progress-basic.service"

echo 'boot progress unit tests passed'
