#!/usr/bin/env python3
"""Exercise module seeding and depmod invalidation without privileged mounts."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest


SCRIPT = Path(__file__).resolve().parent / "prepare-persistence-modules"


class PersistenceModulesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.module_root = self.root / "modules/test-kernel"
        self.updates = self.module_root / "updates"
        self.updates.mkdir(parents=True)
        self.baseline = self.root / "baseline/info"
        self.installed = self.root / "opkg/A/info"
        self.baseline.mkdir(parents=True)
        self.installed.mkdir(parents=True)
        self.immutable = self.root / "immutable"
        (self.immutable / "usr").mkdir(parents=True)
        self.build_id = self.root / "build-id"
        self.build_id.write_text("build-one\n")
        self.cmdline = self.root / "cmdline"
        self.cmdline.write_text("rauc.slot=A\n")
        self.log = self.root / "commands.jsonl"
        self.state = self.module_root / ".onekvm-depmod-state"

        source = SCRIPT.read_text()
        for old, new in {
            "/proc/cmdline": str(self.cmdline),
            "storage_root=/mnt/storage/onekvm": f"storage_root={self.root}/storage",
            "module_root=/usr/lib/modules/$kernel_release": f"module_root={self.root}/modules/$kernel_release",
            "opkg_root=/data/pkg-state/slots/$slot/opkg": f"opkg_root={self.root}/opkg/$slot",
            "baseline=/usr/share/onekvm/opkg-baseline": f"baseline={self.root}/baseline",
            "immutable_root=/mnt/.rofs": f"immutable_root={self.immutable}",
            "runtime_dir=/run/onekvm": f"runtime_dir={self.root}/run",
            "/usr/share/onekvm/build-id": str(self.build_id),
            "/usr/share/onekvm/kernel-magic": str(self.root / "kernel-magic"),
            # A real bind makes these the same tree after mount. Using one
            # directory lets the unprivileged fixture inspect real metadata.
            "persistent_module_updates=$storage_root/kernel-modules/$slot/$kernel_release/updates": "persistent_module_updates=$module_updates",
        }.items():
            self.assertIn(old, source)
            source = source.replace(old, new)
        self.script = self.root / "prepare-modules"
        self.script.write_text(source)

        self.bin = self.root / "bin"
        self.bin.mkdir()
        stub = self.bin / "stub"
        stub.write_text("""#!/usr/bin/env python3
import json, os, pathlib, sys, time
name = pathlib.Path(sys.argv[0]).name
if name == 'uname':
    print('test-kernel')
    sys.exit(0)
if name == 'mountpoint':
    sys.exit(0 if os.environ.get('ALREADY_MOUNTED') else 1)
with open(os.environ['COMMAND_LOG'], 'a') as log:
    log.write(json.dumps([name] + sys.argv[1:]) + '\\n')
if name == 'cmp':
    os.execv(os.environ['REAL_CMP'], ['cmp'] + sys.argv[1:])
if name == 'depmod':
    time.sleep(float(os.environ.get('DEPMOD_DELAY', '0')))
    if os.environ.get('FAIL_DEPMOD'):
        sys.exit(1)
    root = pathlib.Path(os.environ['MODULE_ROOT'])
    for index in ['modules.dep', 'modules.dep.bin', 'modules.alias', 'modules.alias.bin']:
        (root / index).write_text('generated index\\n')
""")
        stub.chmod(0o755)
        for command in ["uname", "mountpoint", "mount", "depmod", "cmp"]:
            (self.bin / command).symlink_to(stub)
        self.env = {
            **os.environ,
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "COMMAND_LOG": str(self.log),
            "MODULE_ROOT": str(self.module_root),
            "REAL_CMP": shutil.which("cmp"),
        }

    def run_script(self, success=True, **env):
        result = subprocess.run(
            ["sh", str(self.script)], env={**self.env, **env},
            text=True, capture_output=True, timeout=15,
        )
        if success:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
        self.assertFalse(list(self.module_root.glob(".onekvm-depmod-state.*")))
        self.assertFalse(list((self.root / "run").glob(".onekvm-depmod-*")))
        return result

    def calls(self, command):
        records = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return [record for record in records if record[0] == command]

    def seed_manifest_module(self):
        installed = self.updates / "group/seed.ko"
        immutable = Path(str(self.immutable) + str(installed))
        immutable.parent.mkdir(parents=True)
        immutable.write_bytes(b"immutable module")
        for info in [self.baseline, self.installed]:
            (info / "onekvm-kernel-module-group.list").write_text(str(installed) + "\n")
        return installed

    def test_duplicate_manifests_seed_once_and_unchanged_boot_skips_depmod(self):
        installed = self.seed_manifest_module()
        self.run_script()
        self.assertEqual(installed.read_bytes(), b"immutable module")
        self.assertEqual(len(self.calls("depmod")), 1)
        self.assertTrue(self.state.exists())
        self.run_script()
        self.assertEqual(len(self.calls("depmod")), 1)
        module_comparisons = [call for call in self.calls("cmp") if call[-1].endswith(".ko")]
        self.assertEqual(len(module_comparisons), 1)

    def test_replacement_preserving_size_and_mtime_invalidates_cache(self):
        module = self.updates / "local.ko"
        module.write_bytes(b"old")
        self.run_script()
        previous = module.stat()
        time.sleep(0.005)
        module.write_bytes(b"new")
        os.utime(module, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        self.run_script()
        self.assertEqual(len(self.calls("depmod")), 2)

    def test_new_magic_uses_new_tree_and_does_not_restore_old_packages(self):
        installed = self.seed_manifest_module()
        magic_file = self.root / "kernel-magic"
        magic_file.write_text("sha256:" + "a" * 64 + "\n")
        control = self.baseline / "onekvm-kernel-module-group.control"
        control.write_text("X-OneKVM-Kernel-Magic: sha256:" + "a" * 64 + "\n")
        self.run_script()
        first = self.root / ("storage/kernel-modules/A/test-kernel/" + "a" * 64 + "/updates/group/seed.ko")
        self.assertEqual(first.read_bytes(), b"immutable module")
        magic_file.write_text("sha256:" + "b" * 64 + "\n")
        self.run_script()
        second = self.root / ("storage/kernel-modules/A/test-kernel/" + "b" * 64 + "/updates/group/seed.ko")
        self.assertFalse(second.exists())
        self.assertTrue(first.exists())  # Preserve the previous slot/kernel for rollback.
        self.assertEqual(len(self.calls("depmod")), 2)
        control.write_text("X-OneKVM-Kernel-Magic: sha256:" + "b" * 64 + "\n")
        self.run_script()
        self.assertEqual(second.read_bytes(), b"immutable module")

    def test_invalid_magic_refuses_mount_and_depmod(self):
        (self.root / "kernel-magic").write_text("sha256:../../old\n")
        self.run_script(success=False)
        self.assertFalse(self.calls("mount"))
        self.assertFalse(self.calls("depmod"))

    def test_added_and_removed_compressed_module_outside_updates(self):
        self.run_script()
        module = self.module_root / "extra/optional.ko.xz"
        module.parent.mkdir()
        module.write_bytes(b"compressed module")
        self.run_script()
        module.unlink()
        self.run_script()
        self.assertEqual(len(self.calls("depmod")), 3)

    def test_missing_or_replaced_indexes_invalidate_cache(self):
        self.run_script()
        (self.module_root / "modules.dep.bin").unlink()
        self.run_script()
        (self.module_root / "modules.alias").write_text("package replaced this index\n")
        self.run_script()
        self.assertEqual(len(self.calls("depmod")), 3)

    def test_same_release_new_image_or_slot_invalidates_cache(self):
        self.run_script()
        self.build_id.write_text("build-two\n")
        self.run_script()
        self.cmdline.write_text("rauc.slot=B\n")
        self.run_script()
        self.assertEqual(len(self.calls("depmod")), 3)

    def test_failed_depmod_keeps_previous_state_and_retries(self):
        self.run_script()
        previous = self.state.read_bytes()
        (self.updates / "new.ko").write_bytes(b"new module")
        self.run_script(success=False, FAIL_DEPMOD="1")
        self.assertEqual(self.state.read_bytes(), previous)
        self.run_script()
        self.assertEqual(len(self.calls("depmod")), 3)
        self.assertNotEqual(self.state.read_bytes(), previous)

    def test_existing_bind_checks_indexes_without_remount_or_reseed(self):
        installed = self.seed_manifest_module()
        installed.parent.mkdir(parents=True, exist_ok=True)
        installed.write_bytes(b"installed update")
        self.run_script(ALREADY_MOUNTED="1")
        self.assertTrue(self.state.exists())
        self.assertEqual(len(self.calls("depmod")), 1)
        self.assertEqual(installed.read_bytes(), b"installed update")
        self.assertFalse(self.calls("mount"))
        self.run_script(ALREADY_MOUNTED="1")
        self.assertEqual(len(self.calls("depmod")), 1)
        self.assertFalse(self.calls("mount"))

    def test_new_extra_module_after_bind_invalidates_indexes(self):
        self.run_script(ALREADY_MOUNTED="1")
        module = self.module_root / "extra/onekvm/runtime.ko"
        module.parent.mkdir(parents=True)
        module.write_bytes(b"new runtime module")
        self.run_script(ALREADY_MOUNTED="1")
        self.assertEqual(len(self.calls("depmod")), 2)
        self.assertFalse(self.calls("mount"))

    def test_existing_bind_with_missing_index_rebuilds(self):
        self.run_script(ALREADY_MOUNTED="1")
        (self.module_root / "modules.dep.bin").unlink()
        self.run_script(ALREADY_MOUNTED="1")
        self.assertEqual(len(self.calls("depmod")), 2)
        self.assertFalse(self.calls("mount"))

    def test_concurrent_callers_rebuild_indexes_once(self):
        env = {**self.env, "ALREADY_MOUNTED": "1", "DEPMOD_DELAY": "0.2"}
        processes = [subprocess.Popen(["sh", str(self.script)], env=env,
                        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                     for _ in range(4)]
        for process in processes:
            stdout, stderr = process.communicate(timeout=15)
            self.assertEqual(process.returncode, 0, stdout + stderr)
        self.assertEqual(len(self.calls("depmod")), 1)
        self.assertFalse(self.calls("mount"))


if __name__ == "__main__":
    unittest.main()
