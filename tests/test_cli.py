import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from omvnotifier import channels, cli, enrich, message, render
from omvnotifier import config as config_module

from helpers import (
    LSBLK_DEVICES, MONIT_FS_BODY, MONIT_FS_SUBJECT, make_channel, make_config, raw_channel, write_config,
)


def fail_channel(name, error):
    def deliver(channel, rendered, config):
        if channel.name == name:
            raise error
    return deliver


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config_path = Path(self.tmp.name) / "config.json"
        self.message_path = Path(self.tmp.name) / "message.txt"
        self.env = mock.patch.dict(os.environ, {
            config_module.CONFIG_PATH_ENV: str(self.config_path),
            "OMV_NOTIFICATION_SUBJECT": MONIT_FS_SUBJECT,
            "OMV_NOTIFICATION_DATE": "Fri, 04 Sep 2026 10:31:09 +0100",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.deliver = mock.Mock()
        patcher = mock.patch.object(channels, "deliver", self.deliver)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(enrich, "list_block_devices", mock.Mock(return_value=LSBLK_DEVICES))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(cli, "SYSLOG_SOCKET", os.path.join(self.tmp.name, "no-syslog"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def dispatch(self, body=MONIT_FS_BODY):
        self.message_path.write_text(body, encoding="utf-8")
        return self.run_cli("dispatch", str(self.message_path), "sender@example.org", "admin@example.org")


class DispatchTest(CliTestCase):
    def test_delivers_to_matching_channels_with_enrichment(self):
        write_config(self.config_path)
        code, _, err = self.dispatch()
        self.assertEqual(code, 0)
        self.deliver.assert_called_once()
        channel, rendered, config = self.deliver.call_args.args
        self.assertEqual(channel.name, "Discord")
        self.assertIn("Disk Media back under the space threshold", rendered.title)
        self.assertIn("Shared folders: movies, tv", rendered.text)
        self.assertIn("delivered 'monit-filesystem' event to channel 'Discord'", err)

    def test_delivery_error_does_not_stop_other_channels(self):
        write_config(self.config_path, channels=[
            raw_channel(uuid="1", name="A", type="discord", url="https://d/x"),
            raw_channel(uuid="2", name="B", type="discord", url="https://d/y"),
        ])
        self.deliver.side_effect = fail_channel("A", channels.DeliveryError("boom"))
        code, _, err = self.dispatch()
        self.assertEqual(code, 0)
        self.assertEqual(self.deliver.call_count, 2)
        self.assertIn("channel 'A' (discord): boom", err)

    def test_delivers_to_channels_at_the_same_time(self):
        write_config(self.config_path, channels=[
            raw_channel(uuid="1", name="A", type="discord", url="https://d/x"),
            raw_channel(uuid="2", name="B", type="discord", url="https://d/y"),
        ])
        both_started = threading.Barrier(2, timeout=2)
        self.deliver.side_effect = lambda channel, rendered, config: both_started.wait()
        code, _, err = self.dispatch()
        self.assertEqual(code, 0)
        self.assertIn("delivered 'monit-filesystem' event to channel 'A'", err)
        self.assertIn("delivered 'monit-filesystem' event to channel 'B'", err)

    def test_no_matching_channel(self):
        write_config(self.config_path, channels=[raw_channel(events="smart")])
        code, _, err = self.dispatch()
        self.assertEqual(code, 0)
        self.deliver.assert_not_called()
        self.assertIn("no channel accepts event 'monit-filesystem'", err)

    def test_disabled_plugin(self):
        write_config(self.config_path, enable=False)
        self.assertEqual(self.dispatch()[0], 0)
        self.deliver.assert_not_called()

    def test_missing_config_exits_zero(self):
        code, _, err = self.dispatch()
        self.assertEqual(code, 0)
        self.assertIn("does not exist", err)
        self.deliver.assert_not_called()

    def test_missing_message_file_exits_zero(self):
        write_config(self.config_path)
        code, _, err = self.run_cli("dispatch", str(self.message_path))
        self.assertEqual(code, 0)
        self.assertIn("cannot read message file", err)

    def test_unexpected_exception_exits_zero(self):
        write_config(self.config_path)
        enrich.list_block_devices.side_effect = RuntimeError("unexpected")
        code, _, err = self.dispatch()
        self.assertEqual(code, 0)
        self.assertIn("unhandled error in dispatch", err)

    def test_unexpected_channel_error_does_not_stop_other_channels(self):
        write_config(self.config_path, channels=[
            raw_channel(uuid="1", name="A", type="discord", url="https://d/x"),
            raw_channel(uuid="2", name="B", type="discord", url="https://d/y"),
        ])
        self.deliver.side_effect = fail_channel("A", ValueError("bad header"))
        code, _, err = self.dispatch()
        self.assertEqual(code, 0)
        self.assertEqual(self.deliver.call_count, 2)
        self.assertIn("channel 'A' (discord): unexpected error", err)
        self.assertIn("ValueError: bad header", err)
        self.assertIn("delivered 'monit-filesystem' event to channel 'B'", err)

    def test_ignores_own_email_copy(self):
        write_config(self.config_path)
        body = "--===============1==\nContent-Type: text/plain; charset=\"utf-8\"\n" \
               "Content-Transfer-Encoding: 7bit\nX-OMV-Notifier: 1\n\nstoragecenter: Disk\n"
        code, _, err = self.dispatch(body)
        self.assertEqual(code, 0)
        self.deliver.assert_not_called()
        self.assertIn("ignoring message sent by omv-notifier itself", err)

    def test_own_message_mark_in_content_is_not_trusted(self):
        write_config(self.config_path)
        for body in (
            MONIT_FS_BODY + "X-OMV-Notifier: 1\n",
            "X-OMV-Notifier: 1\n\n" + MONIT_FS_BODY,
            "--===============1==\nContent-Type: text/plain\n\nX-OMV-Notifier: 1\n",
        ):
            self.deliver.reset_mock()
            code, _, _ = self.dispatch(body)
            self.assertEqual(code, 0)
            self.deliver.assert_called_once()

    def test_mark_matches_a_real_email_channel_message(self):
        sent = []
        smtp = mock.MagicMock()
        smtp.__enter__.return_value = smtp
        smtp.send_message.side_effect = lambda email, **kwargs: sent.append(email)
        config = make_config()
        rendered = render.render(message.test_notification("nas"), config)
        with mock.patch.object(channels, "_smtp", return_value=smtp):
            channels._email(make_channel(type="email"), rendered, config)
        body = sent[0].as_string().split("\n\n", 1)[1]
        self.assertTrue(cli._OWN_MESSAGE.match(body))

    def test_lsblk_failure_still_delivers(self):
        write_config(self.config_path)
        enrich.list_block_devices.side_effect = enrich.EnrichError("no lsblk")
        code, _, err = self.dispatch()
        self.assertEqual(code, 0)
        self.deliver.assert_called_once()
        self.assertIn("block device lookup failed", err)


class TestCommandTest(CliTestCase):
    def test_sends_test_notification(self):
        write_config(self.config_path)
        code, out, _ = self.run_cli("test", "22222222-2222-4222-8222-222222222222")
        self.assertEqual(code, 0)
        self.assertIn("Test notification sent to 'Phone' (ntfy)", out)
        channel, rendered, _ = self.deliver.call_args.args
        self.assertEqual(channel.type, "ntfy")
        self.assertEqual(rendered.title, "storagecenter: Test notification")

    def test_unknown_channel(self):
        write_config(self.config_path)
        code, _, err = self.run_cli("test", "nope")
        self.assertEqual(code, 1)
        self.assertIn("not found", err)

    def test_disabled_channel_is_refused(self):
        write_config(self.config_path, channels=[raw_channel(uuid="3", name="Off", enable=False)])
        code, _, err = self.run_cli("test", "3")
        self.assertEqual(code, 1)
        self.assertIn("channel 'Off' is disabled", err)
        self.deliver.assert_not_called()

    def test_delivery_failure_is_reported(self):
        write_config(self.config_path)
        self.deliver.side_effect = channels.DeliveryError("HTTP 404 from ntfy.sh: not found")
        code, _, err = self.run_cli("test", "22222222-2222-4222-8222-222222222222")
        self.assertEqual(code, 1)
        self.assertIn("channel 'Phone' (ntfy): HTTP 404", err)

    def test_missing_config(self):
        code, _, err = self.run_cli("test", "x")
        self.assertEqual(code, 1)
        self.assertIn("does not exist", err)


class CheckMTProxyCommandTest(CliTestCase):
    SECRET = "dd" + "b" * 32

    def check(self, **overrides):
        settings = {
            "mtproxy": f"tg://proxy?server=proxy.example&port=443&secret={self.SECRET}",
            "apiid": "123456", "apihash": "a" * 32, "chatid": "42",
        }
        settings.update(overrides)
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(settings))):
            return self.run_cli("check-mtproxy")

    def test_valid_settings(self):
        self.assertEqual(self.check(), (0, "", ""))

    def test_invalid_link_is_reported_without_the_secret(self):
        code, out, err = self.check(mtproxy=f"tg://proxy?server=proxy.example&port=0&secret={self.SECRET}")
        self.assertEqual(code, 1)
        self.assertEqual(err.strip(), "the MTProxy link is not a valid Telegram proxy link")
        self.assertNotIn(self.SECRET, out + err)

    def test_invalid_api_id_is_reported(self):
        code, _, err = self.check(apiid="abc")
        self.assertEqual(code, 1)
        self.assertIn("API ID", err)


class EventsCommandTest(CliTestCase):
    def test_prints_json(self):
        code, out, _ = self.run_cli("events")
        self.assertEqual(code, 0)
        classes = json.loads(out)
        self.assertEqual(classes[0], {"value": "monit-filesystem", "text": "Monitoring: file systems"})


if __name__ == "__main__":
    unittest.main()
