import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


POSTINST = Path(__file__).resolve().parents[1] / "debian" / "postinst"


@unittest.skipUnless(shutil.which("dash"), "postinst requires dash")
class PostinstTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        etc = self.root / "etc"
        for directory in ("default", "openmediavault-notifier", "postfix"):
            (etc / directory).mkdir(parents=True)
        (etc / "default/openmediavault").touch()
        (self.root / "helper-functions").write_text(
            'omv_config_get() { echo 0; }\nomv_module_set_dirty() { touch "$POSTINST_TEST_ROOT/dirty"; }\n'
        )
        self.marker = etc / "openmediavault-notifier/mtproxy.purging"
        self.marker.with_name("mtproxy.lifecycle.lock").touch()
        self.script = self.root / "postinst"
        self.script.write_text(
            POSTINST.read_text()
            .replace(". /etc/default/openmediavault", '. "$POSTINST_TEST_ROOT/etc/default/openmediavault"')
            .replace('"/etc/', '"$POSTINST_TEST_ROOT/etc/')
            .replace("9</etc/openmediavault-notifier/mtproxy.lifecycle.lock",
                     '9<"$POSTINST_TEST_ROOT/etc/openmediavault-notifier/mtproxy.lifecycle.lock"')
            .replace("/usr/share/openmediavault/scripts/helper-functions", '"$POSTINST_TEST_ROOT/helper-functions"')
        )
        for command in ("omv-confdbadm", "postmap", "dpkg-trigger"):
            self.stub(command, "exit 0")
        self.stub("flock", 'test ! -f "$POSTINST_TEST_ROOT/lock-busy"')
        self.stub("omv-env", r"""
case "$1" in
    get) test -f "$POSTINST_TEST_ROOT/maps" && cat "$POSTINST_TEST_ROOT/maps";;
    set) printf '%s\n' "$4" > "$POSTINST_TEST_ROOT/maps";;
esac
""")
        self.stub("omv-salt", """
case "$*" in
    *notifier) test -f "$POSTINST_TEST_ROOT/notifier-ready";;
    *postfix) touch "$POSTINST_TEST_ROOT/postfix-deployed";;
esac
""")

    def stub(self, name, script):
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)

    def configure(self):
        return subprocess.run(
            ["dash", str(self.script), "configure", "8.1.0"],
            env={**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "POSTINST_TEST_ROOT": str(self.root)},
            capture_output=True, text=True, check=False,
        )

    def test_failed_reinstall_runs_postfix_and_can_retry_notifier_configuration(self):
        self.marker.touch()

        first = self.configure()

        self.assertEqual(first.returncode, 1, first.stderr)
        self.assertTrue(self.marker.exists())
        self.assertTrue((self.root / "dirty").exists())
        self.assertTrue((self.root / "postfix-deployed").exists())
        self.assertIn("dpkg --configure openmediavault-notifier", first.stderr)

        (self.root / "notifier-ready").touch()
        lock_busy = self.root / "lock-busy"
        lock_busy.touch()
        retry = self.configure()
        self.assertEqual(retry.returncode, 1, retry.stderr)
        self.assertTrue(self.marker.exists())
        self.assertIn("dpkg --configure openmediavault-notifier", retry.stderr)

        lock_busy.unlink()
        retry = self.configure()

        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertFalse(self.marker.exists())

    def test_first_install_still_allows_web_apply_on_deployment_failure(self):
        result = self.configure()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("apply the pending changes in the web interface", result.stderr)
