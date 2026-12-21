#!/usr/bin/env python3
"""Check carrier geometry, root detection and oversized roots before creating output."""
import importlib.util
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('builder', Path(__file__).resolve().parent / 'build-image.py')
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)
CAPACITY = 128 * 1024 * 1024
MIB = 1024 * 1024


def fat32(path, sectors, used_bytes):
    """A FAT32 image of SECTORS sectors whose last used cluster ends at USED_BYTES."""
    reserved, fat_sectors = 32, (sectors * 4 + 511) // 512
    data = reserved + 2 * fat_sectors
    bpb = bytearray(512)
    # Media descriptor 0xf8 at 21, as mkfs.fat writes it.
    struct.pack_into('<HBHBHHBH', bpb, 11, 512, 1, reserved, 2, 0, 0, 0xF8, 0)
    struct.pack_into('<II', bpb, 32, sectors, fat_sectors)
    bpb[510:512] = b'\x55\xaa'
    last = (used_bytes // 512) - data + 1
    with path.open('wb') as dest:
        dest.truncate(sectors * 512)
        dest.write(bpb)
        for n in (2, last):
            dest.seek(reserved * 512 + 4 * n)
            dest.write(struct.pack('<I', 0x0fffffff))
        dest.seek(used_bytes - 1)
        dest.write(b'\x01')
        # Free space that must not reach the image.
        dest.seek(sectors * 512 - 1)
        dest.write(b'\x02')


def slot_bytes(profile):
    return builder.LAYOUTS[profile][4] * 512

class ImageTests(unittest.TestCase):
    def inputs(self, directory, profile, size=4096, fs='squashfs'):
        boot, root = directory / 'boot', directory / 'root'
        if profile in builder.BOOT_PREFIX_PROFILES:
            # The used FAT ends 3 KiB into its 36th MiB.
            fat32(boot, builder.LAYOUTS[profile][2], 35 * MIB + 3072)
        else:
            with boot.open('wb') as dest:
                dest.truncate((builder.LAYOUTS[profile][2] * 512) if profile == 'pro-emmc' else 36 * 1024 * 1024)
        with root.open('wb') as dest:
            if size and fs == 'squashfs':
                header = bytearray(48)
                header[:4] = b'hsqs'
                struct.pack_into('<Q', header, 40, size)
                dest.write(header)
            elif size and fs == 'erofs':
                header = bytearray(1024 + 128)
                struct.pack_into('<I', header, 1024, 0xE0F5E1E2)
                header[1024 + 12] = 12
                struct.pack_into('<I', header, 1024 + 36, size >> 12)
                dest.write(header)
            dest.truncate(size)
        return boot, root

    def test_root_type_is_detected_and_recorded(self):
        for fs in ('squashfs', 'erofs'):
            with self.subTest(fs=fs), tempfile.TemporaryDirectory() as work:
                directory = Path(work)
                boot, root = self.inputs(directory, 'pro-sd', 8192, fs)
                self.assertEqual(builder.root_image(root), (fs, 8192))
                output = directory / 'image'
                builder.build('pro-sd', boot, root, output, 'test')
                manifest = dict(line.split('=', 1) for line in Path(str(output) + '.manifest').read_text().splitlines())
                self.assertEqual(manifest['rootfstype'], fs)

    def test_protected_carrier_includes_tree_and_parity(self):
        for fs in ('squashfs', 'erofs'):
            with self.subTest(fs=fs), tempfile.TemporaryDirectory() as work:
                directory = Path(work)
                boot, root = self.inputs(directory, 'pro-sd', 8192, fs)
                output = directory / 'image'
                with self.assertRaisesRegex(ValueError, 'incomplete verity'):
                    builder.build('pro-sd', boot, root, output, 'test', verity=True)
                with root.open('ab') as dest:
                    dest.write(b'x' * (3 * 4096))
                builder.build('pro-sd', boot, root, output, 'test', verity=True)
                with output.open('rb') as image:
                    image.seek(-512 - 5 * 4096, 2)
                    self.assertEqual(image.read(5 * 4096), root.read_bytes())
                    self.assertEqual(struct.unpack_from('<H', image.read(512), 16)[0], 2)

    def test_unknown_root_format_is_rejected_without_output(self):
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            boot, root = self.inputs(directory, 'pro-sd', 8192, 'ext4')
            output = directory / 'image'
            with self.assertRaisesRegex(ValueError, 'neither SquashFS nor EROFS'):
                builder.build('pro-sd', boot, root, output, 'test')
            self.assertFalse(output.exists())

    def test_all_media_have_128_mib_and_preserve_cube_alignment(self):
        expected = {'nanokvm': (264192, 528384, 790528),
                    'pro-sd': (264192, 526336, 788480),
                    'pro-emmc': (303104, 565248, 827392)}
        for profile, offsets in expected.items():
            with self.subTest(profile=profile):
                _, _, _, a, count, b, data = builder.LAYOUTS[profile]
                self.assertEqual(builder.LAYOUTS[profile][2] * 512, CAPACITY)
                self.assertEqual(count * 512, CAPACITY)
                self.assertEqual((a, b, data), offsets)
                self.assertEqual((b - a, data - b), (count + (2048 if profile == 'nanokvm' else 0), count))

    def test_carrier_manifest_and_partition_table(self):
        for profile in builder.LAYOUTS:
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as work:
                directory = Path(work)
                boot, root = self.inputs(directory, profile)
                output = directory / 'image'
                builder.build(profile, boot, root, output, 'test')
                manifest = dict(line.split('=', 1) for line in Path(str(output) + '.manifest').read_text().splitlines())
                self.assertEqual(int(manifest['file_size']), output.stat().st_size)
                self.assertEqual(int(manifest['trailer_offset']), int(manifest['image_size']))
                self.assertEqual(int(manifest['trailer_size']), builder.TRAILER_SIZE)
                with output.open('rb') as source:
                    source.seek(-builder.TRAILER_SIZE, 2)
                    trailer = source.read(builder.TRAILER_SIZE)
                self.assertEqual(trailer[:16], builder.TRAILER_MAGIC)
                self.assertEqual(struct.unpack_from('<HHBBHQ', trailer, 16),
                                 (builder.TRAILER_VERSION, builder.TRAILER_METADATA_SIZE,
                                  builder.PROFILE_IDS[profile], builder.MEDIA_IDS[profile], 0,
                                  int(manifest['image_size'])))
                self.assertEqual(trailer[36:68].hex(), manifest['payload_sha256'])
                self.assertEqual(trailer[-builder.TRAILER_HASH_SIZE:].hex(), manifest['image_sha256'])
                self.assertEqual(manifest['file_sha256'], builder.digest(output))
                self.assertEqual(Path(str(output) + '.sha256').read_text().split()[0],
                                 manifest['file_sha256'])
                self.assertEqual(int(manifest['rootfs_slot_bytes']), slot_bytes(profile))
                self.assertEqual(int(manifest['installed_boot_sectors']) * 512, CAPACITY)
                self.assertEqual(int(manifest['installed_rootfs_a_start_sector']), builder.LAYOUTS[profile][3])
                self.assertEqual(int(manifest['userdata_start_sector']), builder.LAYOUTS[profile][6])
                if profile == 'pro-emmc':
                    self.assertEqual(manifest['blkdevparts'],
                                     'mmcblk0:128M@20971520(pro-boot),128M@155189248(pro-rootfs-a),128M(pro-rootfs-b),-(pro-userdata)')
                    self.assertEqual(manifest['bootloader_preserve_bytes'], '20971520')
                    self.assertNotIn('boot_selector_offset', manifest)
                    with output.open('rb') as source:
                        self.assertEqual(source.read(512), bytes(512))
                elif profile in builder.BOOT_PREFIX_PROFILES:
                    disk_id, boot_at, boot_size, root_at = builder.LAYOUTS[profile][:4]
                    with output.open('rb') as source:
                        mbr = source.read(512)
                        source.seek(boot_at * 512 + 35 * MIB + 3071)
                        last_used = source.read(1)
                        source.seek((boot_at + boot_size) * 512 - 1)
                        free_end = source.read(1)
                    self.assertEqual(struct.unpack_from('<I', mbr, 440)[0], disk_id)
                    self.assertEqual(struct.unpack_from('<II', mbr, 454), (boot_at, boot_size))
                    self.assertEqual(struct.unpack_from('<II', mbr, 470), (root_at, 8))
                    self.assertEqual(int(manifest['boot_prefix_bytes']), 36 * MIB)
                    self.assertEqual(manifest['boot_sha256'], builder.digest(boot, size=36 * MIB))
                    # The prefix keeps the last used cluster; the rest of p1 is not written.
                    self.assertEqual((last_used, free_end), (b'\x01', b'\x00'))
                    self.assertEqual(output.stat().st_size, root_at * 512 + 4096 + 512)
                else:
                    with output.open('rb') as source:
                        mbr = source.read(512)
                    self.assertEqual(mbr[510:512], b'\x55\xaa')
                    self.assertEqual(struct.unpack_from('<II', mbr, 454),
                                     (builder.LAYOUTS[profile][1], 36 * 2048))
                    source_root = 37 * 2048
                    self.assertEqual(struct.unpack_from('<II', mbr, 470), (source_root, 8))
                    self.assertEqual(output.stat().st_size, source_root * 512 + 4096 + 512)
                    self.assertLess(output.stat().st_size, CAPACITY)

    def test_policy_capability_is_explicit_and_covered_by_digest(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled), tempfile.TemporaryDirectory() as work:
                directory = Path(work)
                output = directory / 'payload'
                output.write_bytes(b'test payload')
                payload_hash, image_hash = builder.append_trailer(output, 'nanokvm', 12, 'test', enabled)
                trailer = output.read_bytes()[12:]
                self.assertEqual(struct.unpack_from('<H', trailer, 22)[0], int(enabled))
                self.assertEqual(builder.digest(output, size=12), payload_hash)
                self.assertEqual(builder.digest(output, size=12 + 480), image_hash)

    def test_exact_slot_capacity_is_accepted(self):
        for profile in ('nanokvm', 'go-sd', 'picokvm-sd'):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as work:
                directory = Path(work)
                boot, root = self.inputs(directory, profile, slot_bytes(profile))
                builder.build(profile, boot, root, directory / 'image', 'test')

    def test_picokvm_has_256_mib_slots_after_its_loaders(self):
        _, boot_at, boot_size, a, count, b, data = builder.LAYOUTS['picokvm-sd']
        self.assertEqual((boot_at, boot_size, a, b, data), (32768, 262144, 294912, 819200, 1343488))
        self.assertEqual(count * 512, 2 * CAPACITY)
        self.assertEqual(builder.PROFILE_IDS['picokvm-sd'], 5)
        self.assertEqual(builder.MACHINE_NAMES['picokvm-sd'], 'onekvm-picokvm')

    def test_go_keeps_the_pro_sd_offsets_and_its_disk_id(self):
        self.assertEqual(builder.LAYOUTS['go-sd'][:4], (0x4f4b5647, 2048, 262144, 264192))
        self.assertEqual(builder.LAYOUTS['go-sd'][4:], builder.LAYOUTS['pro-sd'][4:])
        self.assertIn('go-sd', builder.BOOT_PREFIX_PROFILES)
        self.assertEqual((builder.PROFILE_IDS['go-sd'], builder.MEDIA_IDS['go-sd']), (4, 1))
        self.assertEqual(builder.MACHINE_NAMES['go-sd'], 'onekvm-nanokvm-go')
        self.assertEqual(len(set(builder.PROFILE_IDS.values())), len(builder.PROFILE_IDS))

    def test_go_writes_root_a_at_the_installed_p2_after_the_used_fat(self):
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            boot, root = self.inputs(directory, 'go-sd', 8192)
            output = directory / 'image'
            builder.build('go-sd', boot, root, output, 'test')
            with output.open('rb') as source:
                mbr = source.read(512)
                source.seek(264192 * 512)
                self.assertEqual(source.read(4), b'hsqs')
            # p1 is the whole FAT32 partition, active; p2 holds only the root image.
            self.assertEqual((mbr[446], mbr[450]), (0x80, 0x0c))
            self.assertEqual(struct.unpack_from('<II', mbr, 454), (2048, 262144))
            self.assertEqual(struct.unpack_from('<II', mbr, 470), (264192, 16))
            self.assertEqual(mbr[478:510], bytes(32))
            # The free FAT space between the prefix and p2 stays a hole.
            fd = os.open(output, os.O_RDONLY)
            try:
                self.assertEqual(os.lseek(fd, 2048 * 512 + 36 * MIB, os.SEEK_HOLE), 2048 * 512 + 36 * MIB)
                self.assertEqual(os.lseek(fd, 2048 * 512 + 36 * MIB, os.SEEK_DATA), 264192 * 512)
            finally:
                os.close(fd)
            manifest = dict(line.split('=', 1) for line in Path(str(output) + '.manifest').read_text().splitlines())
            self.assertEqual(manifest['bootloader_firmware'], 'spl-atf-uboot-in-fat')
            self.assertEqual(manifest['rootfs_b_firstboot'], 'copy-A')
            self.assertEqual(manifest['first_boot_partitions'], '2')

    def test_picokvm_raw_loaders_go_between_the_mbr_and_the_boot_partition(self):
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            boot, root = self.inputs(directory, 'picokvm-sd')
            idbloader, uboot = directory / 'idbloader.img', directory / 'u-boot.img'
            idbloader.write_bytes(b'RKNS' + bytes(100))
            uboot.write_bytes(b'\x27\x05\x19\x56' + bytes(200))
            output = directory / 'image'
            builder.build('picokvm-sd', boot, root, output, 'test',
                          [(idbloader, 64 * 512), (uboot, 16384 * 512)])
            data = output.read_bytes()
            self.assertEqual(data[64 * 512:64 * 512 + 104], idbloader.read_bytes())
            self.assertEqual(data[16384 * 512:16384 * 512 + 204], uboot.read_bytes())
            manifest = dict(line.split('=', 1) for line in Path(str(output) + '.manifest').read_text().splitlines())
            self.assertEqual(manifest['raw_idbloader_img_offset'], str(64 * 512))
            self.assertEqual(manifest['raw_u_boot_img_sha256'], builder.digest(uboot))
            for at in (0, 32768 * 512 - 100):
                with self.subTest(at=at), self.assertRaisesRegex(ValueError, 'between the MBR'):
                    builder.build('picokvm-sd', boot, root, directory / 'bad', 'test', [(uboot, at)])
            with self.assertRaisesRegex(ValueError, 'no raw payloads'):
                boot, root = self.inputs(directory, 'nanokvm')
                builder.build('nanokvm', boot, root, directory / 'bad', 'test', [(uboot, 16384 * 512)])

    def test_boot_prefix_needs_the_whole_installed_fat(self):
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            _, root = self.inputs(directory, 'picokvm-sd')
            boot = directory / 'small'
            fat32(boot, 131072, 3 * MIB)
            with self.assertRaisesRegex(ValueError, 'whole 128 MiB boot partition'):
                builder.build('picokvm-sd', boot, root, directory / 'image', 'test')
            boot = directory / 'lying'
            fat32(boot, 262144, 3 * MIB)
            with boot.open('r+b') as dest:
                dest.seek(32)
                dest.write(struct.pack('<I', 131072))
            with self.assertRaisesRegex(ValueError, 'boot FAT has 131072 sectors'):
                builder.build('picokvm-sd', boot, root, directory / 'image', 'test')
            self.assertFalse((directory / 'image').exists())

    @unittest.skipUnless(shutil.which('mkfs.fat', path=os.environ.get('PATH', '') + ':/usr/sbin:/sbin'),
                         'needs dosfstools')
    def test_used_part_of_a_fat32_made_by_mkfs(self):
        with tempfile.TemporaryDirectory() as work:
            boot = Path(work) / 'boot'
            with boot.open('wb') as dest:
                dest.truncate(CAPACITY)
            mkfs = shutil.which('mkfs.fat', path=os.environ.get('PATH', '') + ':/usr/sbin:/sbin')
            subprocess.run([mkfs, '--invariant', '-F', '32', '-h', '2048', str(boot)], check=True,
                           stdout=subprocess.DEVNULL)
            # Only the root directory cluster after the reserved sectors and both FATs.
            used = builder.fat_used_bytes(boot, CAPACITY // 512)
            self.assertGreater(used, 32 * 512)
            self.assertLess(used, 3 * MIB)

    def test_overflow_and_empty_root_are_rejected_without_output(self):
        for profile in builder.LAYOUTS:
            for size in (0, slot_bytes(profile) + 1):
                with self.subTest(profile=profile, size=size), tempfile.TemporaryDirectory() as work:
                    directory = Path(work)
                    boot, root = self.inputs(directory, profile, size)
                    output = directory / 'image'
                    with self.assertRaisesRegex(ValueError, 'rootfs slot capacity'):
                        builder.build(profile, boot, root, output, 'test')
                    self.assertFalse(output.exists())

if __name__ == '__main__':
    unittest.main()
