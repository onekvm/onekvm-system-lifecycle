#!/usr/bin/env python3
"""Run carrier-expand.sh with BusyBox on disk image files.

sfdisk is the host's util-linux; a partx stub plays the kernel and rebuilds a
fake sysfs from the image's partition table.
"""
import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('builder', HERE / 'build-image.py')
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)
SFDISK = shutil.which('sfdisk') or next((p for p in ('/usr/sbin/sfdisk', '/sbin/sfdisk') if os.path.exists(p)), None)
BUSYBOX = shutil.which('busybox')
MIB = 1024 * 1024

# Plays the kernel: partition nodes and sysfs follow the table on the image.
PARTX = '''#!/usr/bin/env python3
import os, re, subprocess, sys
disk = sys.argv[-1]
sysfs = os.environ['ONEKVM_STORAGE_SYSFS']
name = os.path.basename(disk)
dump = subprocess.run([os.environ['SFDISK'], '-d', disk], capture_output=True, text=True, check=True).stdout
for entry in os.listdir(sysfs):
    if entry.startswith(name + 'p'):
        for leaf in os.listdir(os.path.join(sysfs, entry)):
            os.unlink(os.path.join(sysfs, entry, leaf))
        os.rmdir(os.path.join(sysfs, entry))
os.makedirs(os.path.join(sysfs, name), exist_ok=True)
with open(os.path.join(sysfs, name, 'size'), 'w') as out:
    out.write('%d\\n' % (os.path.getsize(disk) // 512))
for line in dump.splitlines():
    match = re.match(r'\\S+?(\\d+) : start=\\s*(\\d+), size=\\s*(\\d+)', line)
    if not match:
        continue
    number, start, size = match.groups()
    part = os.path.join(sysfs, name + 'p' + number)
    os.makedirs(part)
    for leaf, value in (('partition', number), ('start', start), ('size', size)):
        with open(os.path.join(part, leaf), 'w') as out:
            out.write(value + '\\n')
    open(disk + 'p' + number, 'a').close()
with open(os.environ['PARTX_LOG'], 'a') as log:
    log.write(' '.join(sys.argv[1:]) + '\\n')
'''


def fat32(path, sectors, used_bytes):
    reserved, fat_sectors = 32, (sectors * 4 + 511) // 512
    data = reserved + 2 * fat_sectors
    bpb = bytearray(512)
    struct.pack_into('<HBHBHxHxH', bpb, 11, 512, 1, reserved, 2, 0, 0, 0)
    struct.pack_into('<I4xI', bpb, 32, sectors, fat_sectors)
    bpb[510:512] = b'\x55\xaa'
    last = (used_bytes // 512) - data + 1
    with path.open('wb') as dest:
        dest.truncate(sectors * 512)
        dest.write(bpb)
        for n in (2, last):
            dest.seek(reserved * 512 + 4 * n)
            dest.write(struct.pack('<I', 0x0fffffff))


def squashfs(path, size, used):
    data = bytearray(os.urandom(size))
    data[:4] = b'hsqs'
    struct.pack_into('<Q', data, 40, used)
    path.write_bytes(bytes(data))


@unittest.skipUnless(BUSYBOX and SFDISK, 'needs BusyBox and util-linux sfdisk')
class CarrierExpand(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.work = Path(self.temp.name)
        self.tools = self.work / 'tools'
        self.tools.mkdir()
        for applet in ('hexdump', 'dd', 'sha256sum', 'sed', 'sync', 'sleep', 'cat', 'printf'):
            os.symlink(BUSYBOX, self.tools / applet)
        os.symlink(SFDISK, self.tools / 'sfdisk')
        (self.tools / 'partx').write_text(PARTX)
        (self.tools / 'partx').chmod(0o755)
        self.sysfs = self.work / 'sys'
        self.sysfs.mkdir()
        self.disk = self.work / 'mmcblk1'
        self.env = {'PATH': str(self.tools) + ':/usr/bin:/bin', 'SFDISK': SFDISK,
                    'ONEKVM_STORAGE_SYSFS': str(self.sysfs), 'PARTX_LOG': str(self.work / 'partx.log'),
                    'ONEKVM_DROP_CACHES': str(self.work / 'drop'),
                    'ONEKVM_CMDLINE_FILE': str(self.work / 'cmdline'),
                    'ONEKVM_DT_COMPATIBLE_FILE': str(self.work / 'compatible')}

    def tearDown(self):
        self.temp.cleanup()

    def card(self, profile='go-sd', disk_bytes=1024 * MIB, root_bytes=3 * MIB):
        """Write a build-image.py image to a card of DISK_BYTES, as a writer would."""
        boot, root, image = self.work / 'boot', self.work / 'root', self.work / 'image'
        fat32(boot, builder.LAYOUTS[profile][2], 5 * MIB + 512)
        squashfs(root, root_bytes, root_bytes - 4091)
        builder.build(profile, boot, root, image, 'test')
        with self.disk.open('wb') as dest:
            dest.truncate(disk_bytes)
        with image.open('rb') as source, self.disk.open('r+b') as dest:
            shutil.copyfileobj(source, dest)
        subprocess.run([str(self.tools / 'partx'), '--update', str(self.disk)], env=self.env, check=True)
        return root

    def sh(self, body, profile='go-sd'):
        cmdline, compatible = {
            'go-sd': ('console=ttyS3 rauc.slot=A', b'sipeed,nanokvm-go\0'),
            'picokvm-sd': ('console=ttyS0 rauc.slot=A', b'luckfox,pico-kvm\0'),
        }[profile]
        (self.work / 'cmdline').write_text(cmdline + '\n')
        (self.work / 'compatible').write_bytes(compatible)
        script = '\n'.join((
            '. %s/storage-layout.sh' % HERE, '. %s/carrier-expand.sh' % HERE,
            'onekvm_storage_select || exit 90',
            'disk=%s; root_a=${disk}p2; root_b=${disk}p3' % self.disk,
            body))
        return subprocess.run([BUSYBOX, 'sh', '-c', script], env=self.env, capture_output=True, text=True)

    def table(self):
        dump = subprocess.run([SFDISK, '-d', str(self.disk)], capture_output=True, text=True, check=True).stdout
        return [line.split(' : ', 1)[1] for line in dump.splitlines() if ' : ' in line]

    def state(self, profile='go-sd'):
        return self.sh('onekvm_carrier_state; echo "$carrier_state"', profile).stdout.strip()

    def digest_outside_table(self):
        data = self.disk.read_bytes()
        return hashlib.sha256(data[:440] + data[512:]).hexdigest()

    def test_written_image_is_a_carrier_and_grows_to_the_full_layout(self):
        self.card()
        # Old userdata at its offset survives a rewrite: never wipe it.
        with self.disk.open('r+b') as dest:
            dest.seek(788480 * 512 + 1024)
            dest.write(struct.pack('<I', 0xF2F52010))
        before = self.digest_outside_table()
        self.assertEqual(self.state(), 'carrier')
        result = self.sh('onekvm_carrier_grow_table 524288 && echo "$carrier_state"')
        self.assertEqual(result.stdout.strip(), 'installed', result.stderr)
        self.assertEqual(self.table(), [
            'start=        2048, size=      262144, type=c, bootable',
            'start=      264192, size=      262144, type=83',
            'start=      526336, size=      262144, type=83',
            'start=      788480, size=     1308672, type=83'])
        self.assertEqual(self.disk.read_bytes()[440:444], bytes.fromhex('47564b4f'))
        self.assertEqual(self.digest_outside_table(), before)
        # Running again changes nothing and does not touch the table.
        log = (self.work / 'partx.log').read_text()
        self.assertEqual(self.sh('onekvm_carrier_grow_table 524288').returncode, 0)
        self.assertEqual((self.work / 'partx.log').read_text(), log)

    def entry(self, number, start, size):
        with self.disk.open('r+b') as dest:
            dest.seek(446 + 16 * (number - 1))
            dest.write(struct.pack('<B3sB3sII', 0, b'\xfe\xff\xff', 0x83, b'\xfe\xff\xff', start, size))
        subprocess.run([str(self.tools / 'partx'), '--update', str(self.disk)], env=self.env, check=True)

    def test_existing_userdata_keeps_its_size(self):
        self.card()
        # A p4 without p3 is not a layout we wrote.
        self.entry(4, 788480, 600000)
        self.assertEqual(self.state(), 'unknown')
        self.assertNotEqual(self.sh('onekvm_carrier_grow_table').returncode, 0)
        self.entry(3, 526336, 262144)
        # Nor is a short p2 next to p3.
        self.assertEqual(self.state(), 'unknown')
        self.entry(2, 264192, 262144)
        self.assertEqual(self.state(), 'installed')
        self.assertEqual(self.sh('onekvm_carrier_grow_table').returncode, 0)
        self.assertEqual(self.table()[3], 'start=      788480, size=      600000, type=83')

    def test_small_card_gets_no_userdata(self):
        self.card(disk_bytes=(788480 + 1000) * 512)
        result = self.sh('onekvm_carrier_grow_table 524288 && echo "$carrier_state"')
        self.assertEqual(result.stdout.strip(), 'installed', result.stderr)
        self.assertEqual(len(self.table()), 3)

    def test_unknown_layouts_are_never_written(self):
        self.card()
        for offset, value in ((440, b'\0\0\0\0'), (454, struct.pack('<I', 4096))):
            with self.subTest(offset=offset):
                data = bytearray(self.disk.read_bytes()[:512])
                original = bytes(data)
                data[offset:offset + 4] = value
                with self.disk.open('r+b') as dest:
                    dest.write(data)
                subprocess.run([str(self.tools / 'partx'), '--update', str(self.disk)], env=self.env, check=True)
                before = hashlib.sha256(self.disk.read_bytes()).hexdigest()
                self.assertEqual(self.state(), 'unknown')
                self.assertNotEqual(self.sh('onekvm_carrier_grow_table').returncode, 0)
                self.assertNotEqual(self.sh('onekvm_carrier_copy_root_b').returncode, 0)
                self.assertEqual(hashlib.sha256(self.disk.read_bytes()).hexdigest(), before)
                with self.disk.open('r+b') as dest:
                    dest.write(original)
                subprocess.run([str(self.tools / 'partx'), '--update', str(self.disk)], env=self.env, check=True)

    def test_picokvm_uses_its_own_offsets(self):
        self.card('picokvm-sd', disk_bytes=1024 * MIB)
        self.assertEqual(self.state('picokvm-sd'), 'carrier')
        result = self.sh('onekvm_carrier_grow_table && echo "$carrier_state"', 'picokvm-sd')
        self.assertEqual(result.stdout.strip(), 'installed', result.stderr)
        self.assertEqual(self.table()[1:3], ['start=      294912, size=      524288, type=83',
                                             'start=      819200, size=      524288, type=83'])

    def copy(self, root):
        """Slots as separate files: root A holds ROOT, root B old bytes."""
        Path(str(self.disk) + 'p2').write_bytes(root)
        Path(str(self.disk) + 'p3').write_bytes(b'\xaa' * (8 * MIB))
        return self.sh('onekvm_carrier_copy_root_b')

    def test_root_b_becomes_a_copy_of_root_a(self):
        self.card()
        self.assertEqual(self.sh('onekvm_carrier_grow_table').returncode, 0)
        squashfs(self.work / 'root', 6 * MIB, 3 * MIB + 5)
        root = (self.work / 'root').read_bytes()
        result = self.copy(root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(str(self.disk) + 'p3').read_bytes()[:4 * MIB], root[:4 * MIB])
        self.assertEqual((self.work / 'drop').read_text(), '3\n')

    def test_verity_length_includes_the_trailing_tree_and_parity(self):
        self.card()
        self.assertEqual(self.sh('onekvm_carrier_grow_table').returncode, 0)
        squashfs(self.work / 'root', 6 * MIB, 3 * MIB + 5)
        root = (self.work / 'root').read_bytes()
        self.env['ONEKVM_VERITY_BYTES'] = str(4 * MIB + 4096)
        self.assertEqual(self.copy(root).returncode, 0)
        self.assertEqual(Path(str(self.disk) + 'p3').read_bytes()[:5 * MIB], root[:5 * MIB])
        self.env['ONEKVM_VERITY_BYTES'] = '0'
        self.assertNotEqual(self.copy(root).returncode, 0)

    def test_root_b_needs_a_root_image_and_the_full_layout(self):
        self.card()
        squashfs(self.work / 'root', 2 * MIB, MIB)
        self.assertNotEqual(self.copy((self.work / 'root').read_bytes()).returncode, 0)
        self.assertEqual(self.sh('onekvm_carrier_grow_table').returncode, 0)
        for root in (bytes(2 * MIB), b'hsqs' + bytes(36) + struct.pack('<Q', 1 << 32)):
            with self.subTest(root=root[:4]):
                self.assertNotEqual(self.copy(root).returncode, 0)
                self.assertEqual(Path(str(self.disk) + 'p3').read_bytes()[:16], b'\xaa' * 16)

    def test_erofs_size_is_read_from_its_superblock(self):
        image = bytearray(8192)
        struct.pack_into('<I', image, 1024, 0xE0F5E1E2)
        image[1024 + 12] = 12
        struct.pack_into('<I', image, 1024 + 36, 300)
        (self.work / 'erofs').write_bytes(bytes(image))
        result = self.sh('onekvm_carrier_root_bytes %s' % (self.work / 'erofs'))
        self.assertEqual(result.stdout.strip(), str(300 << 12))
        struct.pack_into('<I', image, 1024 + 80, 0x80)
        (self.work / 'erofs').write_bytes(bytes(image))
        self.assertNotEqual(self.sh('onekvm_carrier_root_bytes %s' % (self.work / 'erofs')).returncode, 0)


if __name__ == '__main__':
    unittest.main()
