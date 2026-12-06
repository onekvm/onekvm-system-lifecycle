#!/bin/sh
# Shared by firstboot, the running system and Recovery. Never guess a disk.
onekvm_storage_error() { echo "OneKVM storage: $*" >&2; return 1; }

# VAR FILE: the first line of FILE in VAR, without starting a process. A last
# line without a newline still counts. Every check below reads one-line sysfs
# or cmdline files, twice per boot before the root switch; starting cat for
# each one cost about 0.1 s per check.
onekvm_read_line() {
    eval "$1="
    IFS= read -r "$1" <"$2" || eval "[ -n \"\${$1}\" ]"
}

onekvm_nanokvm_probe_geometry() {
    [ "$storage_media" = nanokvm ] || return 0
    storage_sysfs=${ONEKVM_STORAGE_SYSFS:-/sys/class/block}
    # New images use a 128 MiB loader. Keep recognizing the shipped 32 MiB
    # layout so RAUC and Recovery upgrades can continue to use old devices.
    [ -r "$storage_sysfs/${disk_name}p1/start" ] || return 0
    [ -r "$storage_sysfs/${disk_name}p1/size" ] || return 0
    onekvm_read_line old_start "$storage_sysfs/${disk_name}p1/start" || return 0
    onekvm_read_line old_size "$storage_sysfs/${disk_name}p1/size" || return 0
    case "$old_start:$old_size" in
        1:65536)
            loader_start=1; loader_size=65536; root_a_start=67584
            storage_geometry=nanokvm-legacy-32m ;;
        1:262144)
            storage_geometry=nanokvm-128m ;;
    esac
}

# Source geometry of a two-partition SD release carrier. Final A/B geometry
# stays separate; callers must also verify the bootgrow marker before writing.
onekvm_storage_carrier_geometry() {
    case "$storage_media" in nanokvm|pro-sd) ;; *) return 1 ;; esac
    storage_sysfs=${ONEKVM_STORAGE_SYSFS:-/sys/class/block}
    [ ! -e "$storage_sysfs/${disk_name}p3" ] &&
        [ ! -e "$storage_sysfs/${disk_name}p4" ] || return 1
    onekvm_read_line carrier_boot_start "$storage_sysfs/${disk_name}p1/start" || return 1
    onekvm_read_line carrier_boot_size "$storage_sysfs/${disk_name}p1/size" || return 1
    onekvm_read_line carrier_root_start "$storage_sysfs/${disk_name}p2/start" || return 1
    onekvm_read_line carrier_root_size "$storage_sysfs/${disk_name}p2/size" || return 1
    case "$carrier_boot_start:$carrier_boot_size:$carrier_root_start:$carrier_root_size" in
        *[!0-9:]*) return 1 ;;
    esac
    [ "$carrier_boot_start" -eq "$loader_start" ] &&
        [ "$carrier_boot_size" -ge 32768 ] && [ "$carrier_boot_size" -le 262144 ] &&
        [ "$((carrier_boot_size % 2048))" -eq 0 ] &&
        [ "$carrier_root_start" -eq "$(((carrier_boot_start + carrier_boot_size + 2047) / 2048 * 2048))" ] &&
        [ "$carrier_root_size" -gt 0 ] && [ "$carrier_root_size" -le "$root_slot_size" ]
}

# NanoKVM Go's U-Boot passes only rauc.slot. Its single SD card is identified by
# the machine here and by the disk signature and exact layout in validation.
onekvm_storage_is_go() {
    tr '\000' '\n' <"${ONEKVM_DT_COMPATIBLE_FILE:-/proc/device-tree/compatible}" 2>/dev/null |
        grep -qx 'sipeed,nanokvm-go'
}

# PicoKVM's U-Boot also passes only rauc.slot; the same checks apply.
onekvm_storage_is_picokvm() {
    tr '\000' '\n' <"${ONEKVM_DT_COMPATIBLE_FILE:-/proc/device-tree/compatible}" 2>/dev/null |
        grep -qx 'luckfox,pico-kvm'
}

onekvm_storage_select() {
    storage_root=; storage_media=; storage_slot=; storage_geometry=
    disk=; disk_name=; loader=; root_a=; root_b=; userdata=
    onekvm_read_line storage_cmdline "${ONEKVM_CMDLINE_FILE:-/proc/cmdline}" || return 1
    for storage_arg in $storage_cmdline; do
        case "$storage_arg" in
            root=*) storage_root=${storage_arg#root=} ;;
            onekvm.media=*) storage_media=${storage_arg#onekvm.media=} ;;
            rauc.slot=A|rauc.slot=B) storage_slot=${storage_arg#rauc.slot=} ;;
        esac
    done
    if [ -z "$storage_root" ] && { onekvm_storage_is_go || onekvm_storage_is_picokvm; }; then
        case "$storage_slot" in
            A) storage_root=/dev/mmcblk1p2 ;;
            B) storage_root=/dev/mmcblk1p3 ;;
        esac
    fi
    case "$storage_root" in
        PARTUUID=4f4b5650-02|PARTUUID=4f4b5650-03)
            [ -z "$storage_media" ] || [ "$storage_media" = pro-sd ] || return 1
            storage_media=pro-sd
            storage_attempt=0
            disk_partition=
            while [ -z "$disk_partition" ] && [ "$storage_attempt" -lt 100 ]; do
                disk_partition=$(blkid -t "$storage_root" -o device 2>/dev/null || true)
                [ -n "$disk_partition" ] && break
                sleep 0.1
                storage_attempt=$((storage_attempt + 1))
            done
            # Multiple matching cards are ambiguous and must never be written.
            case "$disk_partition" in /dev/mmcblk[0-9]p[23]) ;; *) return 1 ;; esac
            disk=${disk_partition%p[23]}
            ;;
        PARTLABEL=pro-rootfs-a|PARTLABEL=pro-rootfs-b)
            [ "$storage_media" = pro-emmc ] || return 1
            disk=/dev/mmcblk0
            ;;
        /dev/mmcblk0p2|/dev/mmcblk0p3)
            [ -z "$storage_media" ] || [ "$storage_media" = nanokvm ] || return 1
            storage_media=nanokvm; disk=/dev/mmcblk0
            ;;
        /dev/mmcblk1p2|/dev/mmcblk1p3)
            if onekvm_storage_is_go; then
                [ -z "$storage_media" ] || [ "$storage_media" = go-sd ] || return 1
                storage_media=go-sd
            elif onekvm_storage_is_picokvm; then
                [ -z "$storage_media" ] || [ "$storage_media" = picokvm-sd ] || return 1
                storage_media=picokvm-sd
            else
                return 1
            fi
            disk=/dev/mmcblk1
            ;;
        *) onekvm_storage_error "unrecognized root device: $storage_root"; return 1 ;;
    esac
    # Keep the positively identified boot volume available for diagnostics even
    # when the slot arguments below prevent storage initialization.
    disk_name=${disk##*/}
    loader=${disk}p1
    case "$storage_root:$storage_slot" in
        PARTUUID=4f4b5650-02:A|PARTUUID=4f4b5650-03:B|PARTLABEL=pro-rootfs-a:A|PARTLABEL=pro-rootfs-b:B|/dev/mmcblk0p2:A|/dev/mmcblk0p3:B|/dev/mmcblk1p2:A|/dev/mmcblk1p3:B) ;;
        *) onekvm_storage_error "root device and boot slot disagree"; return 1 ;;
    esac
    root_a=${disk}p2; root_b=${disk}p3; userdata=${disk}p4
    # Cube and both Pro media use the same 128 MiB read-only root slot capacity.
    root_slot_size=262144
    root_b_gap=0
    # File system that factory reset creates on userdata.
    userdata_fs=f2fs
    # Bytes 440-443 of the MBR, required where the command line names no
    # root PARTUUID (NanoKVM Go and PicoKVM pass only rauc.slot).
    storage_disk_id=
    case "$storage_media" in
        nanokvm)
            loader_start=1; loader_size=262144; root_a_start=264192
            root_b_gap=2048
            userdata_uuid=4f4b564d-0000-4000-8000-000000000004
            storage_compatible='OneKVM NanoKVM' ;;
        pro-sd)
            loader_start=2048; loader_size=262144; root_a_start=264192
            userdata_uuid=4f4b5650-0000-4000-8000-000000000004
            storage_compatible='OneKVM NanoKVM Pro' ;;
        go-sd)
            # Same offsets as the Pro SD card.
            loader_start=2048; loader_size=262144; root_a_start=264192
            storage_disk_id=47564b4f
            userdata_uuid=4f4b5647-0000-4000-8000-000000000004
            storage_compatible='OneKVM NanoKVM Go' ;;
        picokvm-sd)
            # After the MBR, idbloader (sector 64) and U-Boot (sector 16384).
            # 256 MiB slots; PicoKVM creates and mounts ext4 userdata.
            loader_start=32768; loader_size=262144; root_a_start=294912
            root_slot_size=524288
            userdata_fs=ext4
            storage_disk_id=4b504b4f
            userdata_uuid=4f4b504b-0000-4000-8000-000000000004
            storage_compatible='OneKVM PicoKVM' ;;
        pro-emmc)
            # After the SPL/ATF/U-Boot/OP-TEE prefix. Same slot sizes as pro-sd.
            loader_start=40960; loader_size=262144; root_a_start=303104
            userdata_uuid=4f4b5651-0000-4000-8000-000000000004
            storage_compatible='OneKVM NanoKVM Pro' ;;
    esac
    onekvm_nanokvm_probe_geometry
    root_b_start=$((root_a_start + root_slot_size + root_b_gap))
    userdata_start=$((root_b_start + root_slot_size))
    root_slot_bytes=$((root_slot_size * 512))
}

onekvm_storage_validate_disk() {
    storage_sysfs=${ONEKVM_STORAGE_SYSFS:-/sys/class/block}
    [ -b "$disk" ] || return 1
    onekvm_read_line storage_kind "$storage_sysfs/$disk_name/device/type" || return 1
    case "$storage_media:$storage_kind" in nanokvm:SD|pro-sd:SD|go-sd:SD|picokvm-sd:SD|pro-emmc:MMC) ;; *) return 1 ;; esac
    if [ -n "$storage_disk_id" ]; then
        [ "$(hexdump -v -s 440 -n 4 -e '1/1 "%02x"' "$disk" 2>/dev/null)" = "$storage_disk_id" ] || return 1
    fi
}

onekvm_storage_validate_partition() {
    storage_sys=$storage_sysfs/${disk_name}p$1
    onekvm_read_line storage_partition "$storage_sys/partition" &&
        [ "$storage_partition" = "$1" ] &&
        onekvm_read_line storage_start "$storage_sys/start" &&
        [ "$storage_start" = "$2" ] &&
        onekvm_read_line storage_size "$storage_sys/size" || return 1
    case "$storage_size" in ''|*[!0-9]*) return 1 ;; esac
    [ "$storage_size" -ge "$3" ] && { [ "$#" -eq 3 ] || [ "$storage_size" -le "$4" ]; }
}

onekvm_storage_validate_boot_partitions() {
    onekvm_storage_validate_partition 1 "$loader_start" "$loader_size" "$loader_size" &&
        onekvm_storage_validate_partition 2 "$root_a_start" "$1" "$root_slot_size"
}

onekvm_storage_validate() {
    onekvm_storage_validate_disk && onekvm_storage_validate_boot_partitions "$root_slot_size" &&
        onekvm_storage_validate_partition 3 "$root_b_start" "$root_slot_size" "$root_slot_size" &&
        onekvm_storage_validate_partition 4 "$userdata_start" 65536 || return 1
    if [ "$storage_media" = pro-emmc ]; then
        for storage_pair in '1 pro-boot' '2 pro-rootfs-a' '3 pro-rootfs-b' '4 pro-userdata'; do
            set -- $storage_pair
            grep -qx "PARTNAME=$2" "$storage_sysfs/${disk_name}p$1/uevent" || return 1
        done
    fi
}

# Go and PicoKVM release images contain only p1 and root A at their installed
# offsets. Root A holds the used image, then firstboot expands it to a slot.
onekvm_storage_validate_boot_prefix() {
    case "$storage_media" in go-sd|picokvm-sd) ;; *) return 1 ;; esac
    onekvm_storage_validate_disk || return 1
    [ ! -e "$storage_sysfs/${disk_name}p3" ] && [ ! -e "$storage_sysfs/${disk_name}p4" ] &&
        onekvm_storage_validate_boot_partitions 8 && [ -b "$root_a" ] || return 1
    case "$(hexdump -v -s 450 -n 1 -e '1/1 "%02x"' "$disk" 2>/dev/null)" in
        0b|0c|0e) ;; *) return 1 ;;
    esac
    [ "$(hexdump -v -s 466 -n 1 -e '1/1 "%02x"' "$disk" 2>/dev/null)" = 83 ] || return 1
    [ "$(hexdump -v -n 4 -e '1/1 "%02x"' "$root_a" 2>/dev/null)" = 68737173 ] ||
        [ "$(hexdump -v -s 1024 -n 4 -e '1/1 "%02x"' "$root_a" 2>/dev/null)" = e2e1f5e0 ]
}

onekvm_storage_links() {
    onekvm_storage_select && onekvm_storage_validate || return 1
    for storage_pair in "$loader boot" "$root_a rootfs-a" "$root_b rootfs-b" "$userdata userdata"; do
        set -- $storage_pair
        ln -sfn "$1" "/dev/onekvm-$2" || return 1
    done
}
