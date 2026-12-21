#!/bin/sh
# First boot of a boot-prefix SD image (NanoKVM Go, PicoKVM; build-image.py):
# the boot partition and root A already sit at their installed offsets and p2
# holds only the root image. Grow p2 to its slot, add root B and userdata, and
# copy root A to root B.
#
# Root A and the boot partition are only read, and the partition table is a
# single sector, so after a power loss every step simply runs again. Source
# storage-layout.sh and run onekvm_storage_select first.
#
# The initramfs BusyBox has no od -A/-t/-j/-N and its dd takes only
# if/of/bs/count/skip/seek; sfdisk and partx come from util-linux.

# VAR N FIELD: partition N's start or size from sysfs, digits only.
onekvm_carrier_read() {
    onekvm_read_line "$1" "${ONEKVM_STORAGE_SYSFS:-/sys/class/block}/${disk_name}p$2/$3" || return 1
    eval "case \"\${$1}\" in ''|*[!0-9]*) return 1 ;; esac"
}

onekvm_carrier_has() {
    [ -e "${ONEKVM_STORAGE_SYSFS:-/sys/class/block}/${disk_name}p$1" ]
}

# Sets carrier_state: installed (the A/B layout is complete; userdata may be
# missing on a small card), carrier (an image not grown yet) or unknown (a
# layout that is never written).
onekvm_carrier_state() {
    carrier_state=unknown
    [ -n "${storage_disk_id:-}" ] && [ -n "${disk:-}" ] || return 0
    [ "$(hexdump -v -s 440 -n 4 -e '1/1 "%02x"' "$disk" 2>/dev/null)" = "$storage_disk_id" ] || return 0
    onekvm_carrier_read carrier_start 1 start && onekvm_carrier_read carrier_size 1 size || return 0
    [ "$carrier_start:$carrier_size" = "$loader_start:$loader_size" ] || return 0
    onekvm_carrier_read carrier_start 2 start && onekvm_carrier_read carrier_root_size 2 size || return 0
    [ "$carrier_start" = "$root_a_start" ] && [ "$carrier_root_size" -gt 0 ] &&
        [ "$carrier_root_size" -le "$root_slot_size" ] || return 0
    if onekvm_carrier_has 3; then
        onekvm_carrier_read carrier_start 3 start && onekvm_carrier_read carrier_size 3 size || return 0
        [ "$carrier_start:$carrier_size:$carrier_root_size" = "$root_b_start:$root_slot_size:$root_slot_size" ] ||
            return 0
    elif onekvm_carrier_has 4; then
        return 0
    fi
    if onekvm_carrier_has 4; then
        onekvm_carrier_read carrier_start 4 start && [ "$carrier_start" = "$userdata_start" ] || return 0
    fi
    if onekvm_carrier_has 3; then carrier_state=installed; else carrier_state=carrier; fi
}

# Grow p2 to its slot and add p3, and p4 from userdata_start to the end of the
# card when at least MIN_SECTORS (default 65536) are left for it. An existing
# p4 keeps its size. One table write moves no data and wipes no signature.
onekvm_carrier_grow_table() {
    onekvm_carrier_state
    case "$carrier_state" in carrier|installed) ;; *) return 1 ;; esac
    onekvm_read_line carrier_disk_size "${ONEKVM_STORAGE_SYSFS:-/sys/class/block}/$disk_name/size" ||
        return 1
    carrier_userdata=
    if onekvm_carrier_has 4; then
        onekvm_carrier_read carrier_size 4 size || return 1
        carrier_userdata="start=$userdata_start, size=$carrier_size, type=83"
    elif [ "$((carrier_disk_size - userdata_start))" -ge "${1:-65536}" ]; then
        carrier_userdata="start=$userdata_start, type=83"
    fi
    if [ "$carrier_state" = installed ]; then
        { onekvm_carrier_has 4 || [ -z "$carrier_userdata" ]; } && return 0
    fi
    # Keep the boot partition's type and active flag and the disk ID.
    carrier_mbr=$(hexdump -v -s 446 -n 5 -e '1/1 "%02x"' "$disk" 2>/dev/null) || return 1
    carrier_type=${carrier_mbr#????????}
    case "$carrier_mbr" in
        80??????0[bce]) carrier_boot="type=${carrier_type#0}, bootable" ;;
        00??????0[bce]) carrier_boot="type=${carrier_type#0}" ;;
        *) return 1 ;;
    esac
    carrier_id=$(printf '%s' "$storage_disk_id" | sed 's/^\(..\)\(..\)\(..\)\(..\)$/\4\3\2\1/')
    sfdisk --no-reread --no-tell-kernel --wipe never --wipe-partitions never -q "$disk" <<EOF || return 1
label: dos
label-id: 0x$carrier_id
unit: sectors

start=$loader_start, size=$loader_size, $carrier_boot
start=$root_a_start, size=$root_slot_size, type=83
start=$root_b_start, size=$root_slot_size, type=83
$carrier_userdata
EOF
    sync
    partx --update "$disk" 2>/dev/null || return 1
    for carrier_part in 3 ${carrier_userdata:+4}; do
        carrier_wait=0
        until [ -e "${disk}p$carrier_part" ]; do
            carrier_wait=$((carrier_wait + 1))
            [ "$carrier_wait" -lt 10 ] || return 1
            sleep 1
        done
    done
    onekvm_carrier_state
    [ "$carrier_state" = installed ]
}

# Bytes used by the SquashFS or EROFS image on DEVICE. Slot images stay below
# 4 GiB. SquashFS: bytes_used, le64 at 40. EROFS: blocks (le32 at superblock
# + 36) << blkszbits (u8 at superblock + 12), superblock at 1024; 48-bit block
# counts (feature 0x80 at superblock + 80) are rejected.
onekvm_carrier_root_bytes() {
    case "$(hexdump -v -n 4 -e '1/1 "%02x"' "$1" 2>/dev/null)" in
        68737173)
            [ "$(hexdump -v -s 44 -n 4 -e '1/1 "%02x"' "$1" 2>/dev/null)" = 00000000 ] || return 1
            hexdump -s 40 -n 4 -e '1/4 "%u"' "$1" 2>/dev/null
            ;;
        *)
            [ "$(hexdump -v -s 1024 -n 4 -e '1/1 "%02x"' "$1" 2>/dev/null)" = e2e1f5e0 ] || return 1
            carrier_bits=$(hexdump -s 1036 -n 1 -e '1/1 "%u"' "$1" 2>/dev/null) || return 1
            carrier_blocks=$(hexdump -s 1060 -n 4 -e '1/4 "%u"' "$1" 2>/dev/null) || return 1
            carrier_features=$(hexdump -s 1104 -n 4 -e '1/4 "%u"' "$1" 2>/dev/null) || return 1
            [ "$((carrier_features & 128))" -eq 0 ] && [ "$carrier_bits" -ge 9 ] &&
                [ "$carrier_bits" -le 16 ] && [ "$carrier_blocks" -lt "$((1 << (32 - carrier_bits)))" ] ||
                return 1
            echo "$((carrier_blocks << carrier_bits))"
            ;;
    esac
}

# Copy root A's image to root B in 1 MiB blocks, then compare both copies as
# read back from the card.
onekvm_carrier_copy_root_b() {
    onekvm_carrier_state
    [ "$carrier_state" = installed ] || return 1
    # PicoKVM calls us from a chroot, so init passes the boot descriptor's
    # complete byte count across that boundary. Never infer it from padding.
    if [ -n "${ONEKVM_VERITY_BYTES+x}" ]; then
        carrier_bytes=$ONEKVM_VERITY_BYTES
    else
        carrier_bytes=$(onekvm_carrier_root_bytes "$root_a") || return 1
    fi
    case "$carrier_bytes" in ''|*[!0-9]*) return 1 ;; esac
    [ "$carrier_bytes" -ge 4096 ] && [ "$carrier_bytes" -le "$((root_slot_size * 512))" ] || return 1
    carrier_blocks=$(((carrier_bytes + 1048575) / 1048576))
    [ "$((carrier_blocks * 2048))" -le "$root_slot_size" ] || return 1
    dd if="$root_a" of="$root_b" bs=1048576 count="$carrier_blocks" 2>/dev/null || return 1
    sync
    echo 3 >"${ONEKVM_DROP_CACHES:-/proc/sys/vm/drop_caches}" || return 1
    carrier_a=$(dd if="$root_a" bs=1048576 count="$carrier_blocks" 2>/dev/null | sha256sum) || return 1
    carrier_b=$(dd if="$root_b" bs=1048576 count="$carrier_blocks" 2>/dev/null | sha256sum) || return 1
    [ "$carrier_a" = "$carrier_b" ]
}
