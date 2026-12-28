import fcntl
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


POSTRM = Path(__file__).resolve().parents[1] / "debian" / "postrm"


@unittest.skipUnless(shutil.which("dash"), "postrm requires dash")
class PurgeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.config = self.root / "etc/openmediavault-notifier"
        self.state = self.root / "var/lib/openmediavault-notifier"
        for directory in (self.config, self.state, self.root / "etc/default", self.root / "etc/postfix"):
            directory.mkdir(parents=True)
        (self.root / "etc/default/openmediavault").touch()
        (self.root / "helper-functions").write_text('omv_config_delete() { touch "$POSTRM_TEST_ROOT/deleted"; }\n')
        (self.config / "config.json").touch()
        (self.state / "queue.sqlite").touch()
        self.lock = self.config / "mtproxy.lifecycle.lock"
        self.script = self.root / "postrm"
        self.script.write_text(
            POSTRM.read_text()
            .replace("/usr/share/openmediavault/scripts/helper-functions", '"$POSTRM_TEST_ROOT/helper-functions"')
            .replace(". /etc/default/openmediavault", '. "$POSTRM_TEST_ROOT/etc/default/openmediavault"')
            .replace('="/etc/', '="$POSTRM_TEST_ROOT/etc/')
            .replace('="/var/', '="$POSTRM_TEST_ROOT/var/')
            .replace(" /etc/postfix/", ' "$POSTRM_TEST_ROOT"/etc/postfix/')
        )
        self.stub("dpkg-trigger", "exit 0")
        self.stub("postconf", "echo hash:/etc/postfix/transport")
        flock = shutil.which("flock")
        self.stub("flock", f'exec {flock} -n "$1" "$4"')

    def stub(self, name, script):
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)

    def purge(self):
        return subprocess.run(
            ["dash", str(self.script), "purge"],
            env={**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "POSTRM_TEST_ROOT": str(self.root)},
            capture_output=True, text=True, check=False,
        )

    def assert_purged(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "deleted").exists())
        self.assertFalse(self.config.exists())
        self.assertFalse(self.state.exists())

    def test_removes_the_settings_sessions_and_queue(self):
        self.lock.touch()
        self.assert_purged(self.purge())

    def test_running_delivery_postpones_the_purge(self):
        self.lock.touch()
        with self.lock.open("rb") as delivery:
            fcntl.flock(delivery, fcntl.LOCK_SH)

            result = self.purge()

            self.assertEqual(result.returncode, 1)
            self.assertIn("Retry the purge", result.stderr)
            self.assertTrue((self.config / "mtproxy.purging").exists())
            self.assertTrue((self.state / "queue.sqlite").exists())
            self.assertFalse((self.root / "deleted").exists())
        self.assert_purged(self.purge())

    def test_missing_lock_without_sessions_does_not_block_the_purge(self):
        self.assert_purged(self.purge())

    def test_missing_lock_with_sessions_says_how_to_continue(self):
        (self.state / "locks").mkdir()

        result = self.purge()

        self.assertEqual(result.returncode, 1)
        self.assertIn(f"delete {self.state} and purge again", result.stderr)
        self.assertTrue(self.state.exists())
        shutil.rmtree(self.state)
        self.assert_purged(self.purge())
