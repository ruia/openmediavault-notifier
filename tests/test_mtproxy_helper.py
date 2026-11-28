import tempfile
import time
import unittest
from collections import deque
from pathlib import Path

from omvnotifier import mtproto, mtproxy_helper

REQUEST = {
    "api_id": 123456, "api_hash": "a" * 32, "bot_token": "test-token",
    "chat_id": "-1001234567890", "text": "test",
    "proxy": {"server": "proxy.example", "port": 443, "secret": "b" * 32},
}


def auth(state):
    return {"@type": "updateAuthorizationState", "authorization_state": {"@type": state}}


class FakeTD:
    def __init__(self, *, first_auth="authorizationStateReady", failure=None, chat_error=None, revoke_on_send=False):
        self.events = deque()
        self.calls = []
        self.first_auth = first_auth
        self.failure = failure
        self.chat_error = chat_error
        self.revoke_on_send = revoke_on_send
        self.stopped = False

    def send(self, request):
        kind = request["@type"]
        self.calls.append(request)
        response = {"@type": "ok"}
        if kind == "setTdlibParameters":
            self.events.append(auth(self.first_auth))
        elif kind == "addProxy":
            response = {"@type": "proxy", "is_enabled": True}
        elif kind == "checkAuthenticationBotToken":
            self.events.append(auth("authorizationStateReady"))
        elif kind in ("getChat", "createPrivateChat"):
            response = {"@type": "chat", "id": -1001234567890}
            if kind == "getChat" and self.chat_error:
                response, self.chat_error = self.chat_error, None
            if kind == "createPrivateChat":
                response["permissions"] = {"can_send_basic_messages": False}
        elif kind == "sendMessage":
            msg = {"@type": "message", "id": 12, "chat_id": -1001234567890}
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
    def deliver(self, td, *, request=REQUEST):
        with tempfile.TemporaryDirectory() as temp:
            deadline = time.monotonic() + 2
            mtproxy_helper.send(request, Path(temp), lambda: td, deadline, deadline + 1)

    def test_cold_session_confirms_send_through_configured_proxy(self):
        td = FakeTD(first_auth="authorizationStateWaitPhoneNumber")

        self.deliver(td)

        kinds = [call["@type"] for call in td.calls]
        self.assertLess(kinds.index("addProxy"), kinds.index("checkAuthenticationBotToken"))
        self.assertIn("getChat", kinds)
        self.assertEqual(kinds.count("sendMessage"), 1)
        self.assertTrue(td.stopped)

    def test_reauthorizes_invalid_session_once_before_sending(self):
        expired = FakeTD(chat_error={"@type": "error", "code": 401, "message": "SESSION_REVOKED"})
        fresh = FakeTD(first_auth="authorizationStateWaitPhoneNumber")
        clients = iter((expired, fresh))

        with tempfile.TemporaryDirectory() as temp:
            deadline = time.monotonic() + 2
            mtproxy_helper.send(REQUEST, Path(temp), lambda: next(clients), deadline, deadline + 1)

        self.assertTrue(expired.stopped)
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

    def test_cold_private_chat_keeps_the_existing_rights_refresh(self):
        td = FakeTD(chat_error={"@type": "error", "code": 400, "message": "Chat not found"})

        self.deliver(td, request={**REQUEST, "chat_id": "42"})

        kinds = [call["@type"] for call in td.calls]
        self.assertLess(kinds.index("createPrivateChat"), kinds.index("sendMessage"))
        self.assertEqual(kinds.count("getChat"), 2)
        self.assertEqual(kinds.count("sendMessage"), 1)

    def test_revoked_during_send_reports_unconfirmed_delivery_without_restarting(self):
        td = FakeTD(revoke_on_send=True)
        clients = iter((td,))

        with tempfile.TemporaryDirectory() as temp:
            deadline = time.monotonic() + 2
            with self.assertRaisesRegex(mtproxy_helper.DeliveryError, "delivery was not confirmed"):
                mtproxy_helper.send(REQUEST, Path(temp), lambda: next(clients), deadline, deadline + 1)

        self.assertEqual([call["@type"] for call in td.calls].count("sendMessage"), 1)
        self.assertTrue(td.stopped)

    def test_mtproxy_rejects_a_username_before_starting_tdlib(self):
        def make_client():
            self.fail("TDLib must not start for an invalid destination")

        with tempfile.TemporaryDirectory() as temp:
            deadline = time.monotonic() + 2
            with self.assertRaisesRegex(mtproto.MTProtoError, "chat ID must be numeric"):
                mtproxy_helper.send({**REQUEST, "chat_id": "@test_channel"}, Path(temp),
                                    make_client, deadline, deadline + 1)
