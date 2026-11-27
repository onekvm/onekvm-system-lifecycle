#!/usr/bin/env python3
"""Exercise real NanoKVM payloads in a disposable mounted overlay fixture."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
from subprocess import CompletedProcess
import sys
from threading import Thread
from unittest.mock import patch

from test_deployment import PowerLost, deploy, mf, write


def check_fixture(root, lower, old_manifest, new_manifest, packages, slot="B"):
    info = mf.identity(lower)
    rootfs = root / "mnt/.rofs"
    rootfs.symlink_to(lower)
    write(root, "proc/cmdline", f"rauc.slot={slot} onekvm.build-id={info['build_id']}\n")
    write(root, "proc/sys/kernel/osrelease", info["kernel_release"] + "\n")
    db = root / f"data/pkg-state/slots/{slot}/opkg"
    shutil.copytree(mf.image_database(lower), db, dirs_exist_ok=True)
    write(db, ".baseline-build-id", info["build_id"] + "\n")
    write(db, ".baseline-kernel-magic", info["kernel_magic"] + "\n")
    (root / "var/lib/opkg").unlink()
    (root / "var/lib/opkg").symlink_to(db)
    (root / "run/onekvm").mkdir(parents=True, exist_ok=True)
    config = write(root, "mnt/storage/onekvm/config/config.json",
                   '{"users":["current-admin"],"keys":["current-key"]}\n')
    plugin = write(root, "data/onekvm/apps/local/file", "untouched\n")

    class Worker(deploy.Deployment):
        fail = ""

        def check_primary(self):
            return

        def config_preflight(self, before, after):
            return

        def apply(self, identifier, counterpart, nonce):
            super().apply(identifier, counterpart, nonce)
            if self.fail == "power":
                self.fail = ""
                raise PowerLost()

    worker = Worker(root)
    with worker.lock():
        base = worker.base()
        old = worker.store(deploy.read_json(old_manifest), packages)
        new = worker.store(deploy.read_json(new_manifest), packages)
        worker.apply(old, base, "fixture")
        new_core = deploy.selection(worker.load(new)[0])["/usr/bin/onekvm-server"][1]["sha256"]

        class Response(BaseHTTPRequestHandler):
            def do_GET(self):
                failsafe = (worker.fail == "failsafe"
                            and mf.file_digest(root / "usr/bin/onekvm-server") == new_core)
                self.send_response(503 if failsafe else 200)
                self.end_headers()
                if failsafe:
                    self.wfile.write(b'{"mode":"configuration_failsafe"}')
                else:
                    self.wfile.write(b'{"configured":true,"authenticated":false}')

            def log_message(self, _format, *_args):
                return

        runner = deploy.run
        with ThreadingHTTPServer(("127.0.0.1", 0), Response) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def command(*argv, **kwargs):
                if argv[:2] == ("systemctl", "restart"):
                    live = json.loads(config.read_text())
                    write(root, "run/onekvm/ssh/authorized_keys", "\n".join(live["keys"]))
                if argv[:2] == ("systemctl", "show"):
                    value = "123\n" if "MainPID" in argv else f"0.0.0.0:{server.server_port} (Stream)\n"
                    return CompletedProcess(argv, 0, value, "")
                if argv[0] in {"systemctl", "busctl"}:
                    return CompletedProcess(argv, 0, "", "")
                return runner(*argv, **kwargs)

            (root / "proc/123").mkdir()
            (root / "proc/123/exe").symlink_to(root / "usr/bin/onekvm-server")
            with patch.object(deploy, "run", command):
                worker.adopt(old)
                print(f"adopt actual baseline payloads {old}", flush=True)
                worker.switch(new)
                assert worker.state()["current"] == new
                print(f"activate actual candidate payloads {new}", flush=True)
                config.write_text('{"users":["latest-admin"],"keys":["replacement-key"]}\n')
                worker.switch(old, rollback=True)
                assert worker.state()["current"] == old
                ssh = root / "run/onekvm/ssh/authorized_keys"
                assert ssh.read_text() == "replacement-key"
                print("rollback leaves only the latest SSH projection", flush=True)
                worker.fail = "failsafe"
                try:
                    worker.switch(new)
                except mf.Invalid as error:
                    assert "HTTP 503" in str(error), str(error)
                else:
                    raise AssertionError("503 candidate committed")
                assert worker.state()["current"] == old and not worker.pending.exists()
                print("503 response with service active rejects candidate and restores prior set", flush=True)
                worker.fail = "power"
                try:
                    worker.switch(new)
                except PowerLost:
                    worker.recover(worker.state(), boot=True)
                else:
                    raise AssertionError("power-cut injection did not fire")
                assert worker.state()["current"] == old and not worker.pending.exists()
                assert ssh.read_text() == "replacement-key"
                assert plugin.read_text() == "untouched\n"
                worker.check_paths(worker.load(old)[0], worker.load(new)[0])
                print("boot recovery restored exact payloads and extension data remained intact", flush=True)
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    check_fixture(*map(Path, sys.argv[1:]))
