#!/usr/bin/env python3
"""Common compact SD carrier / vendor-offset eMMC image assembly.

The firstboot hook turns either SD carrier into the final four-partition layout.
eMMC uses Linux cmdline partitions, so its bootloader prefix has no MBR.
Boot-prefix carriers (NanoKVM Go, PicoKVM) already hold the installed boot partition and
root A at its installed offset; the image carries only the used part of the
boot FAT, and firstboot adds slot B and userdata without moving anything.
"""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import struct

ROOTFS_SLOT_SECTORS = 128 * 1024 * 1024 // 512
MIB = 1024 * 1024

# The image trailer is deliberately sector-sized.  It is outside every
# partition/payload and is therefore ignored by the boot chain, while a host
# side flasher can inspect it before touching a target device.
TRAILER_SIZE = 512
TRAILER_HASH_SIZE = 32
TRAILER_METADATA_SIZE = TRAILER_SIZE - TRAILER_HASH_SIZE
TRAILER_MAGIC = b'ONEKVM-IMG-META\0'
TRAILER_VERSION = 1
VERITY_TRAILER_VERSION = 2

# Keep the IDs stable: the recovery image installer uses these values without
# Python.  The profile also captures the board family, not only SD vs eMMC.
PROFILE_IDS = {'nanokvm': 1, 'pro-sd': 2, 'pro-emmc': 3, 'go-sd': 4, 'picokvm-sd': 5}
MEDIA_IDS = {'nanokvm': 1, 'pro-sd': 1, 'pro-emmc': 2, 'go-sd': 1, 'picokvm-sd': 1}
MACHINE_NAMES = {'nanokvm': 'onekvm-nanokvm', 'pro-sd': 'onekvm-nanokvm-pro',
                 'pro-emmc': 'onekvm-nanokvm-pro', 'go-sd': 'onekvm-nanokvm-go',
                 'picokvm-sd': 'onekvm-picokvm'}

def layout(disk_id, boot_at, boot_size, root_at, root_b_gap=0, slot=ROOTFS_SLOT_SECTORS):
    return (disk_id, boot_at, boot_size, root_at, slot,
            root_at + slot + root_b_gap,
            root_at + 2 * slot + root_b_gap)

# Stock SPL loads ddrinit, ATF, U-Boot and OP-TEE from fixed offsets.
# optee_b ends at byte 20709376. The four OS partitions use the same sizes
# as the Pro SD card and start on the next 1 MiB boundary. There is no MBR.
PRO_EMMC_BOOT_SECTOR = 20 * 1024 * 1024 // 512
PRO_EMMC_ROOT_SECTOR = PRO_EMMC_BOOT_SECTOR + ROOTFS_SLOT_SECTORS

def emmc_blkdevparts(boot_at, root_at):
    return ('mmcblk0:128M@%d(pro-boot),128M@%d(pro-rootfs-a),'
            '128M(pro-rootfs-b),-(pro-userdata)') % (boot_at * 512, root_at * 512)

LAYOUTS = {
    # Keep the 1 MiB gap before B for the Cube's 2 MiB alignment.
    'nanokvm': layout(0x4f4b564d, 1, 262144, 264192, root_b_gap=2048),
    'pro-sd': layout(0x4f4b5650, 2048, 262144, 264192),
    'pro-emmc': layout(None, PRO_EMMC_BOOT_SECTOR, 262144, PRO_EMMC_ROOT_SECTOR),
    # The Pro SD offsets. The BootROM and SPL load the SPL, BL31 and U-Boot
    # from the first FAT, which firstboot therefore never rebuilds.
    'go-sd': layout(0x4f4b5647, 2048, 262144, 264192),
    # After the MBR, idbloader (sector 64) and U-Boot (sector 16384); 256 MiB slots.
    'picokvm-sd': layout(0x4f4b504b, 32768, 262144, 294912, slot=524288),
}

# The boot input of these profiles is the installed boot FAT at full size.
# Only its used prefix is written, root A sits at its installed offset, and
# firstboot adds slot B and userdata around them.
BOOT_PREFIX_PROFILES = {'go-sd', 'picokvm-sd'}
# Raw payloads (FILE@BYTE_OFFSET) each profile takes. SD profiles take them
# only between the MBR sector and the boot partition.
RAW_PROFILES = {'pro-emmc', 'picokvm-sd'}

# Manifest values that differ by board.
BOOTLOADER_FIRMWARE = {'nanokvm': 'fip-in-fat', 'pro-sd': 'absent', 'pro-emmc': 'absent',
                       'go-sd': 'spl-atf-uboot-in-fat', 'picokvm-sd': 'raw-idbloader-uboot'}
USERDATA_FIRSTBOOT = {'picokvm-sd': 'ext4-preserve-existing'}

def digest(path, offset=0, size=None):
    result = hashlib.sha256()
    with open(path, 'rb') as source:
        source.seek(offset)
        while size is None or size:
            block = source.read(1048576 if size is None else min(size, 1048576))
            if not block:
                if size:
                    raise ValueError('short payload read')
                break
            result.update(block)
            if size is not None:
                size -= len(block)
    return result.hexdigest()


def fat_used_bytes(path, sectors):
    """Bytes from the start of a FAT16/32 image to the end of its last used cluster.

    The image must be a whole file system of exactly SECTORS 512-byte sectors.
    """
    with open(path, 'rb') as source:
        bpb = source.read(512)
        # BPB from offset 11; the media byte at 21 sits between the 16-bit
        # total sector and FAT size fields.
        sector, per_cluster, reserved, fats, root_entries, total16, fat16 = \
            struct.unpack_from('<HBHBHHxH', bpb, 11)
        # FAT32: 32-bit total sectors at 32, FAT size at 36.
        total32, fat32 = struct.unpack_from('<II', bpb, 32)
        if bpb[510:512] != b'\x55\xaa' or sector != 512 or not per_cluster or not fats:
            raise ValueError('boot image is not a FAT file system')
        total = total16 or total32
        fat_sectors = fat16 or fat32
        if total != sectors:
            raise ValueError('boot FAT has %d sectors; the boot partition has %d' % (total, sectors))
        data = reserved + fats * fat_sectors + (root_entries * 32 + sector - 1) // sector
        clusters = (total - data) // per_cluster
        if clusters < 4085:
            raise ValueError('FAT12 boot images are not supported')
        width = 2 if clusters < 65525 else 4
        source.seek(reserved * sector)
        table = source.read(fat_sectors * sector)
    entries = struct.unpack('<%d%s' % (len(table) // width, 'H' if width == 2 else 'I'), table)
    mask = 0xffff if width == 2 else 0x0fffffff
    last = max((n for n in range(2, min(len(entries), clusters + 2)) if entries[n] & mask),
               default=1)
    # Cluster 2 is the first cluster of the data area.
    return (data + (last - 1) * per_cluster) * sector


def _fixed_ascii(value, size, field):
    encoded = value.encode('ascii')
    if not encoded or len(encoded) >= size:
        raise ValueError('%s is empty or too long' % field)
    return encoded + bytes(size - len(encoded))


def make_trailer(profile, payload_size, payload_sha256, build_id, network_policy=False, verity=False):
    """Return metadata followed by its full-image digest placeholder.

    The final digest is calculated by :func:`append_trailer` after the
    metadata has been written.  Keeping the payload digest in metadata lets a
    writer verify exactly the bytes it will copy, without including this
    trailer in the target storage layout.
    """
    if profile not in PROFILE_IDS:
        raise ValueError('unknown image profile: %s' % profile)
    if payload_size <= 0:
        raise ValueError('image payload is empty')
    build = _fixed_ascii(build_id, 96, 'build_id')
    machine = _fixed_ascii(MACHINE_NAMES[profile], 64, 'machine')
    try:
        payload_digest = bytes.fromhex(payload_sha256)
    except ValueError as error:
        raise ValueError('invalid payload SHA-256') from error
    if len(payload_digest) != TRAILER_HASH_SIZE:
        raise ValueError('invalid payload SHA-256 length')

    metadata = bytearray(TRAILER_METADATA_SIZE)
    metadata[:16] = TRAILER_MAGIC
    struct.pack_into('<HHBBHQHH', metadata, 16,
                     VERITY_TRAILER_VERSION if verity else TRAILER_VERSION, TRAILER_METADATA_SIZE,
                     PROFILE_IDS[profile], MEDIA_IDS[profile], int(network_policy),
                     payload_size, 96, 0)
    metadata[36:68] = payload_digest
    metadata[68:164] = build
    struct.pack_into('<HH', metadata, 164, len(MACHINE_NAMES[profile]), 0)
    metadata[168:232] = machine
    return bytes(metadata)


def append_trailer(output, profile, payload_size, build_id, network_policy=False, verity=False):
    payload_sha256 = digest(output, size=payload_size)
    metadata = make_trailer(profile, payload_size, payload_sha256, build_id, network_policy, verity)
    with open(output, 'ab') as dest:
        dest.write(metadata)
        dest.flush()
        os.fsync(dest.fileno())
    full_sha256 = digest(output)
    with open(output, 'ab') as dest:
        dest.write(bytes.fromhex(full_sha256))
        dest.flush()
        os.fsync(dest.fileno())
    assert Path(output).stat().st_size == payload_size + TRAILER_SIZE
    return payload_sha256, full_sha256

def root_image(rootfs):
    """Return (rootfstype, used bytes) of a SquashFS or EROFS root image."""
    with open(rootfs, 'rb') as source:
        header = source.read(1024 + 128)
    if header[:4] == b'hsqs':
        return 'squashfs', struct.unpack_from('<Q', header, 40)[0]
    if len(header) == 1024 + 128 and struct.unpack_from('<I', header, 1024)[0] == 0xE0F5E1E2:
        blkszbits = header[1024 + 12]
        # 48-bit block counts (feature_incompat 0x80) are not used for slots.
        assert not struct.unpack_from('<I', header, 1024 + 80)[0] & 0x80, 'EROFS 48-bit layout'
        return 'erofs', struct.unpack_from('<I', header, 1024 + 36)[0] << blkszbits
    raise ValueError('rootfs is neither SquashFS nor EROFS')


def build(profile, boot, rootfs, output, build_id, raw=(), network_policy=False, verity=False):
    disk_id, boot_at, target_boot_size, target_root_at, slot_size, root_b, data_at = LAYOUTS[profile]
    boot_bytes = Path(boot).stat().st_size
    boot_size = boot_bytes // 512
    boot_prefix = profile in BOOT_PREFIX_PROFILES
    boot_length = boot_bytes
    if profile == 'pro-emmc':
        # Cmdline partitions and vendor raw offsets are fixed on eMMC.
        if boot_size != target_boot_size or boot_bytes % 512:
            raise ValueError('eMMC boot image must match the cmdline partition')
        root_at = target_root_at
    elif boot_prefix:
        if boot_bytes != target_boot_size * 512:
            raise ValueError('boot image must be the whole %d MiB boot partition' %
                             (target_boot_size * 512 // MIB))
        boot_length = min(boot_bytes, (fat_used_bytes(boot, target_boot_size) + MIB - 1) // MIB * MIB)
        root_at = target_root_at
    else:
        if boot_bytes % 1048576 or not 16 * 1048576 <= boot_bytes <= target_boot_size * 512:
            raise ValueError('SD carrier boot must be MiB-aligned and between 16 and 128 MiB')
        root_at = ((boot_at + boot_size + 2047) // 2048) * 2048
    if raw and profile not in RAW_PROFILES:
        raise ValueError('%s images take no raw payloads' % profile)
    root_bytes = Path(rootfs).stat().st_size
    if not 0 < root_bytes <= slot_size * 512:
        raise ValueError('rootfs is %d bytes; rootfs slot capacity is %d bytes (%d MiB)' %
                         (root_bytes, slot_size * 512, slot_size * 512 // MIB))
    rootfstype, root_used = root_image(rootfs)
    assert 4096 <= root_used <= root_bytes
    if verity:
        # Version 1 readers copy only the filesystem. Reject them before
        # they can silently discard the tree and RS(255,253) parity.
        blocks = (root_used + 4095) // 4096
        protected = blocks
        while blocks > 1:
            blocks = (blocks + 127) // 128
            protected += blocks
        if root_bytes != (protected + 2 * ((protected + 252) // 253)) * 4096:
            raise ValueError('incomplete verity root image')
    root_sectors = (root_bytes + 511) // 512
    payloads = [(Path(boot), boot_at * 512, boot_length), (Path(rootfs), root_at * 512, root_bytes)]
    raw = [(Path(path), at, Path(path).stat().st_size) for path, at in raw]
    if disk_id is not None and any(at < 512 or at + size > boot_at * 512 for _, at, size in raw):
        raise ValueError('raw payloads must lie between the MBR and the boot partition')
    payloads.extend(raw)
    image_size = (root_at + root_sectors) * 512
    table = 'cmdline' if profile == 'pro-emmc' else 'mbr'
    ranges = sorted((at, at + size) for _, at, size in payloads)
    assert all(left[1] <= right[0] for left, right in zip(ranges, ranges[1:])), 'overlapping payloads'
    assert ranges[-1][1] <= image_size
    with open(output, 'wb') as dest:
        dest.truncate(image_size)
        if disk_id is not None:
            mbr = bytearray(512)
            struct.pack_into('<I', mbr, 440, disk_id)
            for i, (active, kind, start, size) in enumerate([
                    (0x80, 0x0e if profile == 'pro-sd' else 0x0c, boot_at,
                     target_boot_size if boot_prefix else boot_size),
                    (0, 0x83, root_at, root_sectors)]):
                struct.pack_into('<B3sB3sII', mbr, 446 + 16 * i, active, b'\xfe\xff\xff',
                                 kind, b'\xfe\xff\xff', start, size)
            mbr[510:512] = b'\x55\xaa'
            dest.write(mbr)
        for path, at, size in payloads:
            dest.seek(at)
            with open(path, 'rb') as source:
                left = size
                while left:
                    block = source.read(min(left, 1048576))
                    if not block:
                        raise ValueError('short payload read: %s' % path)
                    dest.write(block)
                    left -= len(block)
        dest.flush()
        os.fsync(dest.fileno())
    for path, at, size in payloads:
        assert digest(path, size=size) == digest(output, at, size), 'payload checksum mismatch'
    if profile == 'pro-emmc':
        fd = os.open(output, os.O_RDONLY)
        assert os.lseek(fd, 0, os.SEEK_DATA) >= boot_at * 512, 'vendor boot prefix was written'
        os.close(fd)
    payload_sha256, image_sha256 = append_trailer(output, profile, image_size, build_id, network_policy, verity)
    file_sha256 = digest(output)
    manifest = dict(build_id=build_id, media=profile, image_size=image_size,
                    file_size=image_size + TRAILER_SIZE,
                    trailer_offset=image_size, trailer_size=TRAILER_SIZE,
                    metadata_version=VERITY_TRAILER_VERSION if verity else TRAILER_VERSION,
                    network_policy=int(network_policy),
                    payload_sha256=payload_sha256, image_sha256=image_sha256,
                    file_sha256=file_sha256,
                    partition_table=table, rootfstype=rootfstype, overlay='shared-upper',
                    first_boot_partitions=4 if table == 'cmdline' else 2, target_partitions=4,
                    rootfs_bytes=root_bytes, rootfs_slot_bytes=slot_size * 512,
                    rootfs_sha256=digest(rootfs), boot_sha256=digest(boot, size=boot_length),
                    userdata_firstboot=USERDATA_FIRSTBOOT.get(
                        profile, 'f2fs-preserve-existing-ext4-or-f2fs'),
                    boot_start_sector=boot_at,
                    boot_sectors=target_boot_size if boot_prefix else boot_size,
                    rootfs_a_start_sector=root_at,
                    installed_boot_sectors=target_boot_size,
                    installed_rootfs_a_start_sector=target_root_at,
                    rootfs_b_start_sector=root_b,
                    userdata_start_sector=data_at, bootloader_firmware=BOOTLOADER_FIRMWARE[profile])
    if boot_prefix:
        manifest.update(boot_prefix_bytes=boot_length, rootfs_b_firstboot='copy-A')
    for name, at, size in raw:
        manifest['raw_%s_offset' % name.name.replace('.', '_').replace('-', '_')] = at
        manifest['raw_%s_sha256' % name.name.replace('.', '_').replace('-', '_')] = digest(name)
    if disk_id:
        manifest['disk_id'] = '%08x' % disk_id
    else:
        manifest.update(bootloader_preserve_bytes=boot_at * 512, boot0='absent',
                        rootfs_b_firstboot='copy-A',
                        blkdevparts=emmc_blkdevparts(boot_at, target_root_at))
    Path(str(output) + '.manifest').write_text(''.join('%s=%s\n' % pair for pair in sorted(manifest.items())))
    Path(str(output) + '.sha256').write_text('%s  %s\n' % (file_sha256, Path(output).name))

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    for name in ('profile', 'boot', 'rootfs', 'output', 'build-id'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--raw', action='append', default=[],
                        help='FILE@BYTE_OFFSET (eMMC, or before the boot partition on PicoKVM SD)')
    parser.add_argument('--verity', action='store_true', help='Copy the entire protected slot payload')
    parser.add_argument('--network-policy', action='store_true', help='Rootfs implements installer network policy v1')
    args = parser.parse_args()
    raw = [(Path(pair.rsplit('@', 1)[0]), int(pair.rsplit('@', 1)[1])) for pair in args.raw]
    build(args.profile, args.boot, args.rootfs, args.output, args.build_id, raw, args.network_policy, args.verity)
