import hashlib
import io
import json
import os
import socket
import syslog
import tempfile
import time
import unittest
from collections import deque
from contextlib import redirect_stderr
from functools import partial
from pathlib import Path
from unittest.mock import patch

from helpers import raw_channel, write_config
from omvnotifier import mtproxy_helper, mtproxy_sessions

REQUEST = {
    "api_id": 123456, "api_hash": "a" * 32, "bot_token": "test-token",
    "chat_id": "-1001234567890", "text": "test",
    "proxy": {"server": "proxy.example", "port": 443, "secret": "b" * 32},
}


def auth(state):
    return {"@type": "updateAuthorizationState", "authorization_state": {"@type": state}}


class FakeTD:
    def __init__(self, *, first_auth="authorizationStateReady", failure=None, revoke_on_send=False):
        self.events = deque()
        self.calls = []
        self.first_auth = first_auth
        self.failure = failure
        self.revoke_on_send = revoke_on_send
        self.stopped = False
        self.errors = {}

    def send(self, request):
        kind = request["@type"]
        self.calls.append(request)
        response = {"@type": "ok"}
        if kind in self.errors:
            response = self.errors[kind]
        elif kind == "setTdlibParameters":
            self.events.append(auth(self.first_auth))
        elif kind == "addProxy":
            response = {"@type": "proxy", "is_enabled": True}
        elif kind == "checkAuthenticationBotToken":
            self.events.append(auth("authorizationStateReady"))
        elif kind == "getChat":
            response = {"@type": "chat", "id": request["chat_id"]}
        elif kind == "sendMessage":
            msg = {"@type": "message", "id": 12, "chat_id": request["chat_id"]}
            if self.revoke_on_send:
                self.events.append(auth("authorizationStateLoggingOut"))
                self.events.append(auth("authorizationStateClosed"))
            else:
                self.events.append({
                    "@type": "updateMessageSendFailed" if self.failure else "updateMessageSendSucceeded",
                    "old_message_id": 12, "message": msg, "error": self.failure,
                })
            response = {**msg, "sending_state": {"@type": "messageSendingStatePending"}}
        elif kind in ("close", "destroy"):
            self.events.append(auth("authorizationStateClosed"))
        if "@extra" in request:
            self.events.append({**response, "@extra": request["@extra"]})

    def receive(self):
        return self.events.popleft()

    def stop(self):
        self.stopped = True


class HelperTest(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(os, "geteuid", return_value=1000)
        self.geteuid = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(socket, "getaddrinfo", return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.7", 443)),
        ])
        self.resolve = patcher.start()
        self.addCleanup(patcher.stop)

    def deliver(self, td, *, request=REQUEST):
        with tempfile.TemporaryDirectory() as temp:
            deadline = time.monotonic() + 2
            mtproxy_helper.send(request, int(request["chat_id"]), Path(temp), lambda: td, deadline, deadline + 1)

    def run_helper(self, td, expected, reason, sends, *, lock_wait=2, stale=False, purging=False, started=True):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            if stale:
                (root / ("a" * 64)).mkdir()
            config = root / "config.json"
            config.with_name(mtproxy_sessions.LIFECYCLE_LOCK).touch()
            if purging:
                config.with_name(mtproxy_sessions.PURGING).touch()
            write_config(config, channels=[
                raw_channel(type="telegram", transport="mtproxy", token=REQUEST["bot_token"], chatid=REQUEST["chat_id"]),
            ])
            with (
                patch.object(mtproxy_helper.config, "config_path", return_value=config),
                patch.object(mtproxy_sessions, "prune", partial(mtproxy_sessions.prune, state=root)),
                patch.object(mtproxy_sessions, "open_session", partial(mtproxy_sessions.open_session, state=root)),
                patch.object(mtproxy_helper, "LOCK_WAIT", lock_wait),
                patch.object(mtproxy_helper, "_new_client", return_value=td),
                patch("sys.stdin", io.StringIO(json.dumps(REQUEST))),
                redirect_stderr(io.StringIO()) as errors,
            ):
                status = mtproxy_helper.main()
            self.assertEqual(status, expected, errors.getvalue())
            if reason:
                self.assertIn(reason, errors.getvalue().splitlines()[-1])
            self.assertEqual(td.stopped, started and lock_wait > 0)
            self.assertEqual(sum(call["@type"] == "sendMessage" for call in td.calls), sends)

    def test_cleanup_and_logging_errors_do_not_override_delivery(self):
        for log_error, failure, status in (
            (None, None, 0),
            (OSError(), None, 0),
            (OSError(), {"code": 503, "message": "Unavailable"}, 75),
        ):
            with (
                self.subTest(log_error=log_error, status=status),
                patch.object(mtproxy_sessions, "shutil") as files,
                patch("syslog.syslog", side_effect=log_error) as log,
            ):
                files.rmtree.side_effect = PermissionError("secret path")
                self.run_helper(FakeTD(failure=failure), status, "503: Unavailable" if failure else None,
                                1, stale=True)
                log.assert_called_once_with(syslog.LOG_WARNING, "omv-notifier: could not remove an unused MTProxy session")

    def test_lock_timeout_is_temporary(self):
        self.run_helper(FakeTD(), 75, "lock deadline", 0, lock_wait=0)

    def test_waits_for_a_delivery_that_is_signing_in(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(time, "monotonic", return_value=0) as clock:
            root = Path(temp)
            config = root / "config.json"
            config.with_name(mtproxy_sessions.LIFECYCLE_LOCK).touch()
            write_config(config, channels=[
                raw_channel(type="telegram", transport="mtproxy", token=REQUEST["bot_token"], chatid=REQUEST["chat_id"]),
            ])
            other = mtproxy_sessions.open_session(config, REQUEST["bot_token"], int(REQUEST["chat_id"]), 1, root)
            other.__enter__()

            def sleep(seconds):
                clock.return_value += seconds
                if clock.return_value >= 14 and not td.calls:
                    other.__exit__(None, None, None)

            td = FakeTD()
            with (
                patch.object(time, "sleep", side_effect=sleep),
                patch.object(mtproxy_helper.config, "config_path", return_value=config),
                patch.object(mtproxy_sessions, "prune", partial(mtproxy_sessions.prune, state=root)),
                patch.object(mtproxy_sessions, "open_session", partial(mtproxy_sessions.open_session, state=root)),
                patch.object(mtproxy_helper, "_new_client", return_value=td),
                patch("sys.stdin", io.StringIO(json.dumps(REQUEST))),
                redirect_stderr(io.StringIO()) as errors,
            ):
                self.assertEqual(mtproxy_helper.main(), 0, errors.getvalue())

    def test_interrupted_purge_is_temporary(self):
        self.run_helper(FakeTD(), 75, "sessions are being removed", 0, purging=True, started=False)

    def test_proxy_hostname_is_resolved_by_the_system(self):
        td = FakeTD()
        self.deliver(td)
        self.resolve.assert_called_once_with("proxy.example", 443, type=socket.SOCK_STREAM)
        added = next(call for call in td.calls if call["@type"] == "addProxy")
        self.assertEqual((added["proxy"]["server"], added["proxy"]["port"]), ("192.0.2.7", 443))

    def test_unresolved_proxy_is_temporary(self):
        self.resolve.side_effect = socket.gaierror(-3, "Temporary failure in name resolution")
        self.run_helper(FakeTD(), 75, "proxy: cannot resolve proxy.example: Temporary failure in name resolution", 0)

    def test_proxy_is_enabled_before_tdlib_may_connect(self):
        td = FakeTD()
        self.deliver(td)
        setup = [(call["@type"], call.get("enable"), call.get("type", {}).get("@type")) for call in td.calls[:4]]
        self.assertEqual(setup, [
            ("setNetworkType", None, "networkTypeNone"),
            ("addProxy", True, None),
            ("setTdlibParameters", None, None),
            ("setNetworkType", None, "networkTypeOther"),
        ])

    def test_refuses_to_run_as_root(self):
        self.geteuid.return_value = 0
        self.run_helper(FakeTD(), 1, "runuser -u openmediavault-notify", 0, started=False)

    def test_unavailable_runtime_reports_the_cause(self):
        for error in (OSError("No libtdjson found for Linux armv7l"), ImportError("No module named 'telegram'"),
                      PermissionError(13, "Permission denied", "/var/lib/openmediavault-notifier/locks")):
            with self.subTest(error=error), patch.object(FakeTD, "send", side_effect=error):
                self.run_helper(FakeTD(), 1, str(error), 0)

    def test_invalid_request_is_reported(self):
        for request in ("", "[]", "{}"):
            with (
                self.subTest(request=request),
                patch("sys.stdin", io.StringIO(request)),
                redirect_stderr(io.StringIO()) as errors,
            ):
                self.assertEqual(mtproxy_helper.main(), 1)
                self.assertEqual(errors.getvalue(), "invalid MTProxy helper request\n")

    def test_unexpected_tdlib_reply_is_not_blamed_on_the_request(self):
        td = FakeTD()
        td.errors["getChat"] = {"@type": "chat"}
        with self.assertRaisesRegex(KeyError, "id"):
            self.run_helper(td, 1, None, 0)

    def test_direct_tdlib_errors(self):
        for method, code, message, expected in (
            ("addProxy", 408, "Timeout", 75),
            ("getChat", 408, "Timeout", 75),
            ("sendMessage", 408, "Timeout", 75),
            ("sendMessage", 429, "Too Many Requests: retry after 10", 75),
            ("sendMessage", 500, "Internal Server Error", 75),
            ("getChat", 400, "Chat not found", 1),
            ("addProxy", 400, "Invalid proxy", 1),
            ("sendMessage", 403, "Forbidden", 1),
            ("sendMessage", 499, "Unknown", 1),
            ("checkAuthenticationBotToken", 401, "ACCESS_TOKEN_INVALID", 1),
        ):
            with self.subTest(method=method, code=code):
                td = FakeTD(first_auth="authorizationStateWaitPhoneNumber")
                td.errors[method] = {"@type": "error", "code": code, "message": message}
                self.run_helper(td, expected, f"{code}: {message}", int(method == "sendMessage"))

    def test_failed_message_and_failed_update_use_the_same_error_codes(self):
        for immediate in (True, False):
            for code, expected in ((503, 75), (403, 1)):
                with self.subTest(immediate=immediate, code=code):
                    error = {"@type": "error", "code": code, "message": "Send failed"}
                    td = FakeTD(failure=error)
                    if immediate:
                        td.errors["sendMessage"] = {
                            "@type": "message", "id": 12,
                            "sending_state": {"@type": "messageSendingStateFailed", "error": error},
                        }
                    self.run_helper(td, expected, f"{code}: Send failed", 1)

    def test_deadline_before_and_after_send(self):
        for stage, status, reason, sends in (
            ("login", 75, "login: deadline expired", 0),
            ("confirmation", 75, "send: delivery was not confirmed", 1),
            ("reset", 75, "could not close the revoked session", 0),
            ("shutdown", 0, None, 1),
        ):
            with self.subTest(stage=stage), patch.object(time, "monotonic", return_value=0) as clock:
                td = FakeTD()
                if stage == "reset":
                    td.errors["getChat"] = {"@type": "error", "code": 401, "message": "SESSION_REVOKED"}
                receive = td.receive

                def receive_until_timeout():
                    event = receive()
                    if (stage == "login" and event == auth("authorizationStateReady")
                            or stage == "confirmation" and event["@type"] == "updateMessageSendSucceeded"
                            or stage in ("reset", "shutdown") and event == auth("authorizationStateClosed")):
                        clock.return_value = 30
                        return None
                    return event

                td.receive = receive_until_timeout
                self.run_helper(td, status, reason, sends)

    def test_cold_session_confirms_send_through_configured_proxy(self):
        td = FakeTD(first_auth="authorizationStateWaitPhoneNumber")

        self.deliver(td)

        kinds = [call["@type"] for call in td.calls]
        self.assertLess(kinds.index("addProxy"), kinds.index("checkAuthenticationBotToken"))
        self.assertIn("getChat", kinds)
        self.assertEqual(kinds.count("sendMessage"), 1)
        self.assertTrue(td.stopped)

    def test_reauthorizes_invalid_session_once_before_sending(self):
        expired = FakeTD()
        expired.errors["getChat"] = {"@type": "error", "code": 401, "message": "SESSION_REVOKED"}
        fresh = FakeTD(first_auth="authorizationStateWaitPhoneNumber")
        clients = iter((expired, fresh))

        with tempfile.TemporaryDirectory() as temp:
            deadline = time.monotonic() + 2
            mtproxy_helper.send(REQUEST, int(REQUEST["chat_id"]), Path(temp), lambda: next(clients), deadline, deadline + 1)

        self.assertTrue(expired.stopped)
        self.assertEqual(expired.calls[-1]["@type"], "destroy")
        self.assertEqual(fresh.calls[-1]["@type"], "close")
        self.assertNotIn("sendMessage", [call["@type"] for call in expired.calls])
        self.assertEqual([call["@type"] for call in fresh.calls].count("sendMessage"), 1)

    def test_reports_async_error_and_does_not_repeat_send(self):
        td = FakeTD(failure={"code": 400, "message": "Not enough rights to send text messages"})

        with self.assertRaisesRegex(mtproxy_helper.DeliveryError, "400: Not enough rights"):
            self.deliver(td)

        kinds = [call["@type"] for call in td.calls]
        self.assertIn("getChat", kinds)
        self.assertEqual(kinds.count("sendMessage"), 1)
        self.assertTrue(td.stopped)

    def test_cold_private_chat_uses_get_chat_once(self):
        td = FakeTD(first_auth="authorizationStateWaitPhoneNumber")

        self.deliver(td, request={**REQUEST, "chat_id": "42"})

        calls = [(call["@type"], call["chat_id"]) for call in td.calls if "chat_id" in call]
        self.assertEqual(calls, [("getChat", 42), ("sendMessage", 42)])

    def test_missing_private_chat_reports_original_error_without_sending(self):
        td = FakeTD()
        td.errors["getChat"] = {"@type": "error", "code": 400, "message": "Chat not found"}

        with self.assertRaisesRegex(mtproxy_helper.TDLibError, "400: Chat not found"):
            self.deliver(td, request={**REQUEST, "chat_id": "42"})

        kinds = [call["@type"] for call in td.calls]
        self.assertEqual(kinds.count("getChat"), 1)
        self.assertNotIn("createPrivateChat", kinds)
        self.assertNotIn("sendMessage", kinds)

    def test_revoked_during_send_reports_unconfirmed_delivery_without_restarting(self):
        td = FakeTD(revoke_on_send=True)
        clients = iter((td,))

        with tempfile.TemporaryDirectory() as temp:
            deadline = time.monotonic() + 2
            with self.assertRaisesRegex(mtproxy_helper.DeliveryError, "delivery was not confirmed"):
                mtproxy_helper.send(REQUEST, int(REQUEST["chat_id"]), Path(temp), lambda: next(clients), deadline, deadline + 1)

        self.assertEqual([call["@type"] for call in td.calls].count("sendMessage"), 1)
        self.assertTrue(td.stopped)

    def test_mtproxy_rejects_a_username_before_starting_tdlib(self):
        request = {**REQUEST, "chat_id": "@test_channel"}
        with (
            patch("sys.stdin", io.StringIO(json.dumps(request))),
            patch.object(mtproxy_helper.config, "config_path", side_effect=AssertionError("unexpected config access")),
            patch.object(mtproxy_helper, "_new_client") as make_client,
            redirect_stderr(io.StringIO()) as errors,
        ):
            self.assertEqual(mtproxy_helper.main(), 1)
        self.assertIn("chat ID must be numeric", errors.getvalue())
        make_client.assert_not_called()

    def test_apply_rejects_the_old_destination_and_preserves_the_bot_session(self):
        token = REQUEST["bot_token"]
        previous_chat_id = "-1009876543210"
        td = FakeTD()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / "config.json"
            config.with_name(mtproxy_sessions.LIFECYCLE_LOCK).touch()
            state = root / "state"
            directory = state / hashlib.sha256(token.encode()).hexdigest()
            directory.mkdir(parents=True)
            database = directory / "tdlib.db"
            database.touch()
            write_config(config, channels=[
                raw_channel(type="telegram", transport="mtproxy", token=token, chatid=previous_chat_id, enable=False),
                raw_channel(type="telegram", transport="mtproxy", token=token, chatid="@legacy"),
                raw_channel(type="telegram", transport="mtproxy", token=token, chatid="-01001234567890"),
            ])

            with (
                patch.object(mtproxy_helper.config, "config_path", return_value=config),
                patch.object(mtproxy_sessions, "prune", partial(mtproxy_sessions.prune, state=state)),
                patch.object(mtproxy_sessions, "open_session", partial(mtproxy_sessions.open_session, state=state)),
                patch.object(mtproxy_helper, "_new_client", return_value=td) as new_client,
                redirect_stderr(io.StringIO()) as errors,
            ):
                with patch("sys.stdin", io.StringIO(json.dumps({**REQUEST, "chat_id": previous_chat_id}))):
                    self.assertEqual(mtproxy_helper.main(), 1)
                self.assertIn("destination", errors.getvalue())
                new_client.assert_not_called()
                with patch("sys.stdin", io.StringIO(json.dumps(REQUEST))):
                    self.assertEqual(mtproxy_helper.main(), 0)

            self.assertTrue(database.exists())
            params = next(call for call in td.calls if call["@type"] == "setTdlibParameters")
            self.assertEqual(params["database_directory"], str(directory))
            sent = [call["chat_id"] for call in td.calls if call["@type"] == "sendMessage"]
            self.assertEqual(sent, [int(REQUEST["chat_id"])])
