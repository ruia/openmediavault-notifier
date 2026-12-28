import base64
import hashlib
import importlib.resources
import itertools
import json
import os
import socket
import sys
import time
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from omvnotifier import config, mtproto, mtproxy_sessions

READY = "authorizationStateReady"
WAIT_TOKEN = "authorizationStateWaitPhoneNumber"
LOGGING_OUT = "authorizationStateLoggingOut"
CLOSING = "authorizationStateClosing"
CLOSED = "authorizationStateClosed"
AUTH_ERRORS = {"AUTH_KEY_UNREGISTERED", "AUTH_KEY_INVALID", "SESSION_REVOKED", "SESSION_EXPIRED"}
CLOSE_RESERVE = 4
LOCK_WAIT = 15


class DeliveryError(RuntimeError):
    pass


class DeliveryTimeout(DeliveryError):
    pass


class ProxyUnresolved(DeliveryError):
    pass


class AuthorizationLost(DeliveryError):
    pass


def _error(stage, error):
    return f"{stage}: TDLib {error.get('code', '?')}: {error.get('message') or 'request failed'}"


# TDLib asks dns.google first and waits 10 seconds for it on networks that block it.
def _resolve(server, port):
    try:
        return socket.getaddrinfo(server, port, type=socket.SOCK_STREAM)[0][4][0]
    except socket.gaierror as exc:
        raise ProxyUnresolved(f"proxy: cannot resolve {server}: {exc.strerror}") from None


class TDLibError(DeliveryError):
    def __init__(self, stage, error):
        super().__init__(_error(stage, error))
        self.code = error.get("code")


class Client:
    def __init__(self, td, deadline):
        self.td = td
        self.deadline = deadline
        self.auth = None
        self.ids = itertools.count()
        self.replies = {}
        self.deliveries = {}
        self.stage = "proxy"
        self.sending = False

    def _check_time(self):
        if time.monotonic() >= self.deadline:
            reason = "delivery was not confirmed" if self.sending else "deadline expired"
            raise DeliveryTimeout(f"{self.stage}: {reason}")

    def read(self):
        self._check_time()
        event = self.td.receive() or {}
        kind = event.get("@type")
        if kind == "updateAuthorizationState":
            self.auth = event["authorization_state"]["@type"]
        elif self.sending and kind in ("updateMessageSendSucceeded", "updateMessageSendFailed"):
            self.deliveries[event["message"]["chat_id"], event["old_message_id"]] = event
        elif "@extra" in event:
            self.replies[event["@extra"]] = event

    def check_auth(self):
        if self.auth == LOGGING_OUT:
            raise AuthorizationLost(f"{self.stage}: TDLib lost authorization")
        if self.auth in (CLOSING, CLOSED):
            raise DeliveryError(f"{self.stage}: TDLib closed the session")

    def begin(self, method, **params):
        self._check_time()
        cid = next(self.ids)
        self.td.send({"@type": method, "@extra": cid, **params})
        return cid

    def response(self, cid):
        while cid not in self.replies:
            self.check_auth()
            self.read()
        event = self.replies.pop(cid)
        if event.get("@type") == "error":
            if event.get("message") in AUTH_ERRORS:
                raise AuthorizationLost(_error(self.stage, event))
            raise TDLibError(self.stage, event)
        self.check_auth()
        return event

    def call(self, method, **params):
        return self.response(self.begin(method, **params))

    def _wait_for_auth(self, *states):
        while self.auth not in states:
            self.check_auth()
            self.read()

    def connect(self, request, directory):
        proxy = request["proxy"]
        address = _resolve(proxy["server"], proxy["port"])
        key = hashlib.sha256(b"omv-notifier-tdlib:" + request["bot_token"].encode()).digest()
        # Queue offline and proxy settings before TDLib loads a saved session.
        offline = self.begin("setNetworkType", type={"@type": "networkTypeNone"})
        proxy_id = self.begin("addProxy", enable=True, proxy={
            "@type": "proxy", "server": address, "port": proxy["port"],
            "type": {"@type": "proxyTypeMtproto", "secret": proxy["secret"]},
        })
        params = self.begin(
            "setTdlibParameters", database_directory=str(directory),
            database_encryption_key=base64.b64encode(key).decode(),
            use_chat_info_database=True, api_id=request["api_id"], api_hash=request["api_hash"],
            system_language_code="en", device_model="OpenMediaVault", application_version="1",
        )
        self.stage = "login"
        self.response(params)
        self.stage = "proxy"
        self.response(offline)
        if not self.response(proxy_id).get("is_enabled"):
            raise DeliveryError("proxy: TDLib did not enable MTProxy")
        self.call("setNetworkType", type={"@type": "networkTypeOther"})
        self.stage = "login"
        self._wait_for_auth(READY, WAIT_TOKEN)
        if self.auth == WAIT_TOKEN:
            self.call("checkAuthenticationBotToken", token=request["bot_token"])
            self._wait_for_auth(READY)

    def find_chat(self, chat_id):
        self.stage = "chat"
        return self.call("getChat", chat_id=chat_id)["id"]

    def post(self, chat, text):
        self.stage = "send"
        self.sending = True
        message = self.call("sendMessage", chat_id=chat, input_message_content={
            "@type": "inputMessageText",
            "text": {"@type": "formattedText", "text": text},
            "link_preview_options": {"@type": "linkPreviewOptions", "is_disabled": True},
        })
        state = message.get("sending_state")
        if state is None:
            return
        if state["@type"] == "messageSendingStateFailed":
            raise TDLibError(self.stage, state.get("error") or {})
        key = (chat, message["id"])
        while key not in self.deliveries:
            self.check_auth()
            self.read()
        event = self.deliveries[key]
        if event["@type"] != "updateMessageSendSucceeded":
            raise TDLibError(self.stage, event.get("error") or {})

    def close(self, deadline, *, reset=False):
        self.stage = "shutdown"
        self.deadline = deadline
        try:
            if self.auth not in (LOGGING_OUT, CLOSING, CLOSED):
                self.begin("destroy" if reset else "close")
            while self.auth != CLOSED:
                self.read()
            return True
        except DeliveryTimeout:
            return False
        finally:
            self.td.stop()


def send(request, chat_id, directory, make_client, deadline, shutdown_deadline):
    for attempt in range(2):
        client = Client(make_client(), deadline)
        reset = False
        try:
            client.connect(request, directory)
            client.post(client.find_chat(chat_id), request["text"])
            return
        except AuthorizationLost as exc:
            if client.sending:
                raise DeliveryError(f"{exc}; delivery was not confirmed") from None
            if attempt:
                raise
            reset = True
        finally:
            # Close the revoked client before reusing its database and lock.
            closed = client.close(deadline if reset else shutdown_deadline, reset=reset)
        if not closed:
            raise DeliveryTimeout("login: could not close the revoked session")


def _new_client():
    from telegram.tdjson import TDJson

    library = importlib.resources.files("telegram").joinpath("lib/libtdjson.so")
    return TDJson(library_path=str(library), verbosity=0)


def _read_request():
    try:
        request = json.load(sys.stdin)
        return request, mtproto.parse_chat_id(request["chat_id"])
    except (KeyError, TypeError, ValueError):
        raise DeliveryError("invalid MTProxy helper request") from None


def main():
    if os.geteuid() == 0:
        print("MTProxy delivery must run as openmediavault-notify, use"
              " 'runuser -u openmediavault-notify -- omv-notifier test <channel uuid>'", file=sys.stderr)
        return 1
    started = time.monotonic()
    deadline = started + mtproto.TIMEOUT - CLOSE_RESERVE
    shutdown_deadline = started + mtproto.TIMEOUT - 1
    try:
        request, chat_id = _read_request()
        config_file = config.config_path()
        mtproxy_sessions.prune(config_file, deadline=deadline, strict=False)
        lock_deadline = min(deadline, time.monotonic() + LOCK_WAIT)
        with mtproxy_sessions.open_session(config_file, request["bot_token"], chat_id, lock_deadline) as directory:
            send(request, chat_id, directory, _new_client, deadline, shutdown_deadline)
    except (DeliveryError, mtproto.MTProtoError, mtproxy_sessions.SessionError, config.ConfigError) as exc:
        print(" ".join(str(exc).splitlines()), file=sys.stderr)
        if isinstance(exc, (DeliveryTimeout, ProxyUnresolved,
                            mtproxy_sessions.SessionTimeout, mtproxy_sessions.Purging)):
            return os.EX_TEMPFAIL
        if isinstance(exc, TDLibError) and (exc.code in (408, 429) or exc.code in range(500, 600)):
            return os.EX_TEMPFAIL
        return 1
    except (ImportError, OSError) as exc:
        reason = " ".join(str(exc).splitlines())
        print(f"MTProxy runtime or session storage is unavailable, see the plugin README: {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
