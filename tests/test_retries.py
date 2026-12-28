import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from omvnotifier import retries
from omvnotifier.render import Rendered

NOW = 1_800_000_000.0
DAY = 24 * 60 * 60
RENDERED = Rendered(title="nas: Disk Media is running out of space", text="text", html="<p>html</p>",
                    severity="warning")


def summary(entries):
    return [(entry.channel, entry.event, entry.rendered, entry.created, entry.attempts) for entry in entries]


class QueueTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.queue = retries.Queue(Path(tmp.name) / "queue.sqlite")

    def test_new_entries_belong_to_the_dispatch_that_sends_them(self):
        pending = self.queue.add(["a", "b"], "smart", RENDERED, NOW)
        self.assertEqual(sorted(pending), ["a", "b"])
        self.assertEqual(self.queue.claim_due(NOW + 60), [])

    def test_an_abandoned_send_is_picked_up_once_its_claim_runs_out(self):
        self.queue.add(["a"], "smart", RENDERED, NOW)
        self.assertEqual(summary(self.queue.claim_due(NOW + retries.CLAIM_SECONDS)), [("a", "smart", RENDERED, NOW, 0)])

    def test_postponed_entry_is_due_after_the_delay_and_claimed_once(self):
        entry = self.queue.add(["a"], "smart", RENDERED, NOW)["a"]
        self.assertEqual(entry.postpone(NOW), retries.DELAYS[0])
        self.assertEqual(self.queue.claim_due(NOW + retries.DELAYS[0] - 1), [])
        self.assertEqual(summary(self.queue.claim_due(NOW + retries.DELAYS[0])), [("a", "smart", RENDERED, NOW, 1)])
        self.assertEqual(self.queue.claim_due(NOW + retries.DELAYS[0]), [])

    def test_gives_up_after_five_retries_within_a_day(self):
        entry = self.queue.add(["a"], "smart", RENDERED, NOW)["a"]
        now, delays = NOW, []
        while (delay := entry.postpone(now)) is not None:
            delays.append(delay)
            now += delay
            entry, = self.queue.claim_due(now)
        self.assertEqual(delays, list(retries.DELAYS))
        self.assertEqual(len(delays), 5)
        self.assertLess(sum(delays), DAY)
        self.assertEqual(entry.attempts, 5)
        self.assertEqual(self.queue.claim_due(now + 10 * DAY), [])

    def test_done_removes_the_entry(self):
        self.queue.add(["a"], "smart", RENDERED, NOW)["a"].done()
        self.assertEqual(self.queue.claim_due(NOW + 10 * DAY), [])

    def test_clear_reports_what_it_removed(self):
        self.queue.add(["a", "b"], "smart", RENDERED, NOW)
        self.assertEqual(self.queue.clear(), 2)
        self.assertEqual(self.queue.clear(), 0)

    def test_unusable_location_names_the_file(self):
        broken = retries.Queue(self.queue.path.parent / "missing" / "queue.sqlite")
        with self.assertRaisesRegex(retries.QueueError, "missing/queue.sqlite"):
            broken.add(["a"], "smart", RENDERED, NOW)


class QueuePathTest(unittest.TestCase):
    def test_default_and_override(self):
        with mock.patch.dict(os.environ, clear=True):
            self.assertEqual(retries.queue_path(), Path("/var/lib/openmediavault-notifier/queue.sqlite"))
        with mock.patch.dict(os.environ, {retries.QUEUE_PATH_ENV: "/srv/queue.sqlite"}):
            self.assertEqual(retries.queue_path(), Path("/srv/queue.sqlite"))
