"""File-root tests for the deployment state machine and archive validation."""

from importlib.machinery import SourceFileLoader
import fcntl
import io
import json
from pathlib import Path
import shutil
from subprocess import CompletedProcess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import deploy_manifest as mf


deploy = SourceFileLoader("onekvm_deploy", str(Path(__file__).with_name("onekvm-deploy"))).load_module()
APPLICATION_FILES = {
    "onekvm-core": "/usr/bin/onekvm-server",
    "onekvm-cli": deploy.CLI_PATH,
    "onekvm-ui": "/usr/share/onekvm/web/index.html",
    "onekvm-l10n-en": "/usr/share/onekvm/l10n/en/messages.json",
    "onekvm-machine-nanokvm": "/usr/share/onekvm/machine.json",
    "onekvm-video-soph-mmf": "/usr/lib/onekvm-video.so",
    "libtest": "/usr/lib/libtest.so",
}


def write(root, path, content):
    target = root / path.lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    return target


def tar(entries):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in entries.items():
            item = tarfile.TarInfo(name)
            item.size = len(data)
            item.mode = 0o644
            archive.addfile(item, io.BytesIO(data))
    return buffer.getvalue()


def ipk(directory, name, version, contents, depends="", architecture="all"):
    fields = f"Package: {name}\nVersion: {version}\nArchitecture: {architecture}\n"
    if depends:
        fields += f"Depends: {depends}\n"
    archives = {"control.tar.gz": tar({"./control": fields.encode()}),
                "data.tar.gz": tar({f".{key}": value.encode() for key, value in contents.items()})}
    file = directory / f"{name}_{version}_{architecture}.ipk"
    with file.open("wb") as output:
        output.write(b"!<arch>\n")
        for key, data in archives.items():
            output.write(f"{key:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(data):<10}`\n".encode())
            output.write(data)
            if len(data) % 2:
                output.write(b"\n")
    return file


class SlotRootFormatTests(unittest.TestCase):
    def test_only_supported_slot_roots_are_detected(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "slot.img"
            image.write_bytes(b"hsqs")
            self.assertEqual(deploy.slot_root_fstype(image), "squashfs")
            image.write_bytes(bytes(1024) + b"\xe2\xe1\xf5\xe0")
            self.assertEqual(deploy.slot_root_fstype(image), "erofs")
            image.write_bytes(bytes(1024) + b"\x10\x20\xf5\xf2")
            with self.assertRaisesRegex(mf.Invalid, "neither SquashFS nor EROFS"):
                deploy.slot_root_fstype(image)


class PowerLost(BaseException):
    pass


class Worker(deploy.Deployment):
    fail = ""
    configured = True
    stop_count = 0

    def check_primary(self):
        if self.fail == "slot":
            raise mf.Invalid("RAUC scheduled another slot")

    def config_preflight(self, before, after):
        if self.fail == "config":
            raise mf.Invalid("incompatible configuration")

    def stop(self):
        self.stop_count += 1
        super().stop()

    def apply(self, identifier, counterpart, nonce):
        super().apply(identifier, counterpart, nonce)
        if self.fail == "power":
            self.fail = ""
            raise PowerLost()

    def health(self, data, configured=None):
        reply = super().health(data, configured)
        if reply != self.configured:
            raise mf.Invalid("fixture configuration differs")
        return reply


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        local = tempfile.TemporaryDirectory()
        self.addCleanup(local.cleanup)
        self.root = Path(local.name)
        self.lower = self.root / "mnt/.rofs"
        self.storage = self.root / "mnt/storage"
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        (self.root / "run/onekvm").mkdir(parents=True)
        self.status = self.root / "data/pkg-state/slots/A/opkg"
        self.kernel_magic = "sha256:" + "f" * 64
        for path, contents in {
            "proc/cmdline": "root=/dev/mmcblk0p2 rauc.slot=A onekvm.build-id=one",
            "proc/sys/kernel/osrelease": "6.18.57",
            "mnt/.rofs/usr/share/onekvm/build-id": "one",
            "mnt/.rofs/usr/share/onekvm/machine": "nanokvm",
            "mnt/.rofs/usr/share/onekvm/kernel-magic": self.kernel_magic,
            "mnt/.rofs/usr/lib/modules/6.18.57/onekvm-build-id": "one",
            "mnt/storage/onekvm/config/config.json": '{"users":["latest-admin"],"keys":["current"]}',
            "data/onekvm/apps/example/file": "plugin data",
        }.items():
            write(self.root, path, contents + "\n")
        stanzas = []
        self.database = mf.image_database(self.lower)
        for name, path in APPLICATION_FILES.items():
            write(self.lower, path, f"{name} old")
            stanza = f"Package: {name}\nVersion: 1\nArchitecture: all\n"
            if name == "onekvm-core":
                stanza += "Depends: onekvm-cli (= 1), libtest (>= 1)\n"
            stanzas.append(stanza + "Status: install ok installed")
            write(self.database, f"info/{name}.list", path + "\n")
            write(self.database, f"info/{name}.control", stanza)
        write(self.database, "status", "\n\n".join(stanzas) + "\n\n")
        shutil.copytree(self.lower / "usr", self.root / "usr")
        shutil.copytree(self.database, self.status)
        write(self.status, ".baseline-build-id", "one")
        write(self.status, ".baseline-kernel-magic", self.kernel_magic)
        (self.root / "var/lib").mkdir(parents=True)
        (self.root / "var/lib/opkg").symlink_to(self.status)
        write(self.root, "/proc/123/exe", "onekvm-core old")
        self.worker = Worker(self.root)
        self.service = "active"
        self.addCleanup(patch.stopall)
        patch.object(deploy, "run", self.command).start()
        self.old = self.worker.base()
        self.new_manif, _ = mf.compose(self.lower, [
            ipk(self.inputs, "onekvm-core", "2.debug1",
                {APPLICATION_FILES["onekvm-core"]: "new core",
                 "/usr/libexec/onekvm/new-helper": "new helper"},
                "onekvm-cli (= 2.debug1), libtest (>= 1)"),
            ipk(self.inputs, "onekvm-cli", "2.debug1", {deploy.CLI_PATH: "new cli"}),
        ])
        self.new = self.worker.store(self.new_manif, self.inputs)
        self.worker.adopt(self.old)

    def command(self, *argv, **kwargs):
        output = ""
        error = ""
        code = 0
        if argv[:2] == ("systemctl", "stop"):
            self.service = "inactive"
        elif argv[:2] == ("systemctl", "start"):
            self.service = "active"
            source = self.root / APPLICATION_FILES["onekvm-core"][1:]
            write(self.root, "/proc/123/exe", source.read_text())
        elif argv[:2] == ("systemctl", "restart"):
            cli = (self.root / deploy.CLI_PATH[1:]).read_text()
            if self.worker.fail == "network" and cli == "new cli":
                raise mf.Invalid("network preparation failed")
            current = json.loads((self.storage / "onekvm/config/config.json").read_text())
            write(self.root, "/run/onekvm/ssh/authorized_keys", "\n".join(current["keys"]))
        elif argv[:2] == ("systemctl", "show"):
            output = "123\n" if "MainPID" in argv else "0.0.0.0:80 (Stream)\n"
        elif argv[:2] == ("systemctl", "is-active") and argv[-1] == deploy.CORE:
            if self.service != "active":
                raise mf.Invalid("Core inactive")
        elif argv[0] == "curl":
            binary = (self.root / "/proc/123/exe".lstrip("/")).read_text()
            if self.worker.fail == "failsafe" and binary == "new core":
                # This Core has an active systemd unit and a PID, but its
                # management listener responds like the real failsafe Core.
                output = '{"mode":"configuration_failsafe"}\n503'
            else:
                output = '{"configured":true,"authenticated":false}\n200'
        return CompletedProcess(argv, code, output, error)

    def test_activate_status_rollback_and_preserve_authorization(self):
        self.worker.switch(self.new)
        self.assertEqual(self.worker.state()["previous"], self.old)
        self.assertEqual(mf.database(self.status / "status")["onekvm-cli"][0]["Version"], "2.debug1")
        write(self.storage, "onekvm/config/config.json", '{"users":["later"],"keys":["replacement"]}')
        self.worker.switch(self.old, rollback=True)
        self.assertEqual(self.worker.state()["current"], self.old)
        self.assertEqual(self.worker.state()["previous"], self.new)
        self.assertEqual(self.worker.state()["last_switch"], "rollback")
        self.assertFalse((self.root / "usr/libexec/onekvm/new-helper").exists())
        self.assertEqual((self.root / "run/onekvm/ssh/authorized_keys").read_text(), "replacement")
        self.assertEqual((self.root / "data/onekvm/apps/example/file").read_text(), "plugin data\n")
        stops = self.worker.stop_count
        self.worker.switch(self.old)
        self.assertEqual(stops, self.worker.stop_count)

    def test_boot_recovery_restores_old_from_durable_intent(self):
        self.worker.fail = "power"
        with self.assertRaises(PowerLost):
            self.worker.switch(self.new)
        self.assertTrue(self.worker.pending.exists())
        self.assertEqual(self.worker.state()["pending"]["from"], self.old)
        database = mf.database(self.status / "status")
        self.assertEqual(database["onekvm-core"][0]["Version"], "2.debug1")
        self.worker.recover(self.worker.state(), boot=True)
        self.assertFalse(self.worker.pending.exists())
        self.assertEqual((self.root / "usr/bin/onekvm-server").read_text(), "onekvm-core old")
        self.assertEqual(mf.database(self.status / "status")["onekvm-cli"][0]["Version"], "1")
        self.command("systemctl", "start", deploy.CORE)
        self.assertEqual(self.worker.switch(self.new), self.new)

    def test_failsafe_and_network_failure_roll_back(self):
        for failure, message in (("failsafe", "503"), ("network", "network preparation failed")):
            with self.subTest(failure=failure):
                self.worker.fail = failure
                with self.assertRaisesRegex(mf.Invalid, message):
                    self.worker.switch(self.new)
                self.assertEqual(self.worker.state()["current"], self.old)
                self.assertNotIn("pending", self.worker.state())
                self.assertEqual((self.root / "usr/bin/onekvm-server").read_text(), "onekvm-core old")
                self.assertEqual(self.service, "active")

    def test_preflight_storage_dependency_config_slot_and_concurrency(self):
        with patch.object(self.worker, "capacity", side_effect=mf.Invalid("insufficient storage")):
            with self.assertRaisesRegex(mf.Invalid, "insufficient storage"):
                self.worker.switch(self.new)
        for failure, message in (("config", "incompatible configuration"), ("slot", "RAUC scheduled")):
            self.worker.fail = failure
            with self.assertRaisesRegex(mf.Invalid, message):
                self.worker.switch(self.new)
        self.worker.fail = ""
        write(self.root, "usr/lib/libtest.so", "unexpected dependency override")
        with self.assertRaisesRegex(mf.Invalid, "immutable dependency"):
            self.worker.switch(self.new)
        with self.worker.lock():
            with self.assertRaisesRegex(mf.Invalid, "another deployment"):
                with self.worker.lock():
                    self.fail("second lock acquired")
        self.assertEqual(self.worker.stop_count, 0)

    def test_audit_and_repair_preserve_unknown_content(self):
        write(self.root, "usr/share/onekvm/web/index.html", "manual edit")
        extra = write(self.root, "usr/share/onekvm/web/private.html", "user asset")
        buffer = io.StringIO()
        with patch("sys.stdout", buffer):
            self.worker.audit([])
        report = {row["path"]: row for row in map(json.loads, buffer.getvalue().splitlines())}
        self.assertEqual(report[APPLICATION_FILES["onekvm-ui"]]["source"], "unknown-override")
        self.assertEqual(report["/usr/share/onekvm/web/private.html"]["source"], "unknown-override")
        self.worker.switch(None, repair=True)
        self.assertEqual((self.root / "usr/share/onekvm/web/index.html").read_text(), "onekvm-ui old")
        self.assertEqual(extra.read_text(), "user asset")
        self.assertEqual(len(list(self.worker.directory.glob("override-*/paths.json"))), 1)

    def test_config_writer_blocks_switch_until_retry(self):
        config = write(self.root, "etc/onekvm/config.json", '{"users":["current"]}')
        lock = write(self.root, "etc/onekvm/config.lock", "")
        lock.chmod(0o600)
        hook = write(self.root, "usr/libexec/onekvm/check-deployment-config", "#!/bin/sh\nexit 0\n")
        hook.chmod(0o700)
        real_preflight = deploy.Deployment.config_preflight.__get__(self.worker)
        with patch.object(self.worker, "config_preflight", real_preflight):
            with lock.open("r+") as writer:
                fcntl.flock(writer, fcntl.LOCK_EX)
                with self.assertRaisesRegex(mf.Invalid, "being written; retry"):
                    self.worker.switch(self.new)
                self.assertEqual(self.worker.stop_count, 0)
                self.assertFalse(self.worker.pending.exists())
                self.assertEqual(self.worker.state()["current"], self.old)
            self.assertEqual(self.worker.switch(self.new), self.new)
        self.assertEqual(config.read_text(), '{"users":["current"]}')

    def test_configuration_change_after_preflight_stops_switch(self):
        path = write(self.root, "etc/onekvm/config.json", '{"users":["first"]}')
        lock = write(self.root, "etc/onekvm/config.lock", "")
        lock.chmod(0o600)
        hook = write(self.root, "usr/libexec/onekvm/check-deployment-config", "#!/bin/sh\nexit 0\n")
        hook.chmod(0o700)
        stop_core = self.worker.stop

        def concurrent_edit():
            stop_core()
            path.write_text('{"users":["latest"]}')

        real_preflight = deploy.Deployment.config_preflight.__get__(self.worker)
        with patch.object(self.worker, "config_preflight", real_preflight), \
             patch.object(self.worker, "stop", concurrent_edit), \
             patch.object(self.worker, "apply", wraps=self.worker.apply) as apply:
            with self.assertRaisesRegex(mf.Invalid, "configuration changed after preflight"):
                self.worker.switch(self.new)
            self.assertEqual([call.args[0] for call in apply.call_args_list], [self.old])
        self.assertEqual(path.read_text(), '{"users":["latest"]}')
        self.assertEqual(self.worker.state()["current"], self.old)
        self.assertFalse(self.worker.pending.exists())

    def test_reject_wrong_hash_required_versions_and_protected_paths(self):
        bad = json.loads(json.dumps(self.new_manif))
        bad["packages"]["onekvm-cli"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(mf.Invalid, "SHA-256 mismatch"):
            self.worker.store(bad, self.inputs)
        lone = ipk(self.inputs, "onekvm-core", "2", {APPLICATION_FILES["onekvm-core"]: "body"})
        with self.assertRaisesRegex(mf.Invalid, "same package version"):
            mf.compose(self.lower, [lone])
        protected = ipk(self.inputs, "onekvm-core", "1", {"/etc/onekvm/config.json": "bad"})
        with self.assertRaisesRegex(mf.Invalid, "outside the application"):
            mf.compose(self.lower, [protected])
        self.assertEqual(self.worker.state()["current"], self.old)

    def test_detach_restores_base_and_releases_guard(self):
        self.worker.switch(self.new)
        self.worker.switch(self.old, detach=True)
        self.assertIsNone(self.worker.state())
        self.assertFalse(self.worker.guard.exists())
        self.assertEqual((self.root / "usr/bin/onekvm-server").read_text(), "onekvm-core old")

    def test_handoff_without_core_restores_both_slot_databases(self):
        self.worker.switch(self.new)
        other = self.worker.slot_database("B")
        shutil.copytree(self.status, other)
        plugin = "Package: third-party\nVersion: 3\nArchitecture: all\nStatus: install user installed\n\n"
        write(other, "status", (other / "status").read_text() + plugin)
        write(other, "info/third-party.list", "/usr/bin/plugin\n")
        write(self.root, "usr/bin/plugin", "third-party")
        config = write(self.storage, "onekvm/config/config.json", '{"users":[],"keys":[]}')
        with patch.object(self.worker, "health", side_effect=AssertionError("Core unavailable")), \
             patch.object(self.worker, "config_preflight", side_effect=AssertionError("no checker")):
            self.worker.handoff_to("B", self.lower, "one")
            self.worker.handoff_to("B", self.lower, "one")
        self.assertIsNone(self.worker.state())
        self.assertFalse(self.worker.guard.exists())
        self.assertFalse((self.root / "usr/libexec/onekvm/new-helper").exists())
        for db in (self.status, other):
            self.assertEqual(mf.database(db / "status")["onekvm-core"][0]["Version"], "1")
        self.assertIn(plugin, (other / "status").read_text())
        self.assertEqual((self.root / "usr/bin/plugin").read_text(), "third-party")
        self.assertEqual(config.read_text(), '{"users":[],"keys":[]}')

    def test_power_cut_in_cross_image_handoff_restores_source_before_retry(self):
        source_only = "usr/bin/source-only"
        write(self.lower, source_only, "source only")
        write(self.root, source_only, "source only")
        listing = self.database / "info/onekvm-core.list"
        write(self.database, "info/onekvm-core.list", listing.read_text() + f"/{source_only}\n")
        target = self.root / "other"
        shutil.copytree(self.lower, target)
        (target / source_only).unlink()
        write(target, "usr/share/onekvm/build-id", "two")
        target_list = mf.image_database(target) / "info/onekvm-core.list"
        target_list.write_text(target_list.read_text().replace(f"/{source_only}\n", ""))
        apply = self.worker.write_path

        def interrupt(path, descriptor, source, nonce):
            apply(path, descriptor, source, nonce)
            if path == "/" + source_only and descriptor is None:
                raise PowerLost()

        with patch.object(self.worker, "write_path", side_effect=interrupt), self.assertRaises(PowerLost):
            self.worker.handoff_to("B", target, "two")
        self.assertTrue(self.worker.handoff.exists())
        self.assertFalse((self.root / source_only).exists())
        self.worker.recover_handoff()
        self.assertFalse(self.worker.handoff.exists())
        self.assertEqual((self.root / source_only).read_text(), "source only")
        self.worker.handoff_to("B", target, "two")
        self.worker.handoff_to("A", None, "one")
        self.assertTrue(self.worker.handoff.exists())
        self.assertEqual((self.root / source_only).read_text(), "source only")
        self.worker.handoff_to("B", target, "two")
        self.assertFalse((self.root / source_only).exists())

    def test_interrupted_application_trial_can_handoff_without_restarting_core(self):
        self.worker.fail = "power"
        with self.assertRaises(PowerLost):
            self.worker.switch(self.new)
        trial = self.worker.state()["pending"]
        temporary = write(self.root, f"usr/bin/.onekvm-server.onekvm-{trial['nonce']}", "partial")
        with patch.object(self.worker, "start", side_effect=AssertionError("Core unavailable")):
            self.worker.handoff_to("B", self.lower, "one")
        self.assertFalse(self.worker.pending.exists())
        self.assertFalse(temporary.exists())
        self.assertEqual((self.root / "usr/bin/onekvm-server").read_text(), "onekvm-core old")

    def test_stale_handoff_retires_guard_without_preparing_another_slot(self):
        self.worker.switch(self.new)
        plan = self.worker.handoff_plan(self.worker.slot_database("B"))
        plan["boot"] = dict(self.worker.boot, build_id="previous-image")
        deploy.save(self.worker.handoff, mf.encoded(plan))
        self.assertTrue(self.worker.guard.exists())
        with patch.object(self.worker, "restore_handoff_source",
                          side_effect=AssertionError("stale source must not be restored")), \
             patch.object(self.worker, "handoff_plan",
                          side_effect=AssertionError("no new deployment handoff needed")):
            self.worker.handoff_to("B", None, "two")
        self.assertFalse(self.worker.handoff.exists())
        self.assertFalse(self.worker.guard.exists())
        self.assertIsNone(self.worker.state())


if __name__ == "__main__":
    unittest.main()
