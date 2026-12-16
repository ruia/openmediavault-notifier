import hashlib
import tempfile
import time
import unittest
from pathlib import Path

from helpers import raw_channel, write_config
from omvnotifier import config, mtproxy_sessions


class SessionsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.config = root / "config.json"
        self.gate = root / "mtproxy.lifecycle.lock"
        self.gate.touch()
        self.state = root / "state"
        self.state.mkdir()

    def session(self, token):
        directory = self.state / hashlib.sha256(token.encode()).hexdigest()
        directory.mkdir()
        (directory / "tdlib.db").touch()
        return directory

    def test_prune_removes_only_unconfigured_sessions(self):
        keep = self.session("active")
        orphan = self.session("old")
        write_config(self.config, channels=[
            raw_channel(type="telegram", transport="mtproxy", token="active", enable=False),
        ])

        mtproxy_sessions.prune(self.config, self.state)

        self.assertTrue((keep / "tdlib.db").is_file())
        self.assertFalse(orphan.exists())

    def test_busy_orphan_survives_until_a_later_prune(self):
        write_config(self.config, channels=[
            raw_channel(type="telegram", transport="mtproxy", token="busy", chatid="42"),
        ])
        with mtproxy_sessions.open_session(self.config, "busy", 42, time.monotonic() + 1, self.state) as directory:
            write_config(self.config, channels=[])
            mtproxy_sessions.prune(self.config, self.state)
            self.assertTrue(directory.is_dir())
        mtproxy_sessions.prune(self.config, self.state)
        self.assertFalse(directory.exists())
        with self.assertRaisesRegex(mtproxy_sessions.SessionError, "no longer"):
            with mtproxy_sessions.open_session(self.config, "busy", 42, time.monotonic() + 1, self.state):
                self.fail("an obsolete request reopened a session")

    def test_purge_marker_prevents_new_session(self):
        write_config(self.config, channels=[
            raw_channel(type="telegram", transport="mtproxy", token="active", chatid="42"),
        ])
        (self.config.parent / "mtproxy.purging").touch()

        with self.assertRaises(mtproxy_sessions.Purging):
            with mtproxy_sessions.open_session(self.config, "active", 42, time.monotonic() + 1, self.state):
                self.fail("a new session started during purge")

        self.assertEqual(list(self.state.iterdir()), [])

    def test_second_delivery_times_out_while_session_is_in_use(self):
        write_config(self.config, channels=[
            raw_channel(type="telegram", transport="mtproxy", token="busy", chatid="42"),
        ])
        with mtproxy_sessions.open_session(self.config, "busy", 42, time.monotonic() + 1, self.state):
            with self.assertRaisesRegex(mtproxy_sessions.SessionTimeout, "another MTProxy delivery is still running"):
                with mtproxy_sessions.open_session(self.config, "busy", 42, time.monotonic() + 0.025, self.state):
                    self.fail("two deliveries opened the same session")

    def test_token_rotation_keeps_old_session_until_last_reference_is_removed(self):
        old = self.session("old-token")
        new = self.session("new-token")
        new_channel = raw_channel(type="telegram", transport="mtproxy", token="new-token")
        old_channel = raw_channel(type="telegram", transport="mtproxy", token="old-token")
        write_config(self.config, channels=[new_channel, old_channel])

        mtproxy_sessions.prune(self.config, self.state)
        self.assertTrue(old.is_dir())
        self.assertTrue(new.is_dir())

        write_config(self.config, channels=[new_channel])
        mtproxy_sessions.prune(self.config, self.state)
        self.assertFalse(old.exists())
        self.assertTrue(new.is_dir())

    def test_bad_configuration_preserves_sessions(self):
        session = self.session("active")
        with self.assertRaises(config.ConfigError):
            mtproxy_sessions.prune(self.config, self.state)
        self.assertTrue(session.is_dir())

        self.config.write_text("broken", encoding="utf-8")
        with self.assertRaises(config.ConfigError):
            mtproxy_sessions.prune(self.config, self.state)
        self.assertTrue(session.is_dir())
