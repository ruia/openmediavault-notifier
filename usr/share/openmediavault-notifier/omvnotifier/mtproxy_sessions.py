import fcntl
import hashlib
import os
import re
import shutil
import syslog
import time
from contextlib import contextmanager
from pathlib import Path

from . import config, mtproto

STATE_DIRECTORY = Path("/var/lib/openmediavault-notifier")
LIFECYCLE_LOCK = "mtproxy.lifecycle.lock"
PURGING = "mtproxy.purging"


class SessionError(RuntimeError):
    pass


class SessionTimeout(SessionError):
    pass


class Purging(SessionError):
    pass


def _key(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _mtproxy_channels(config_file):
    return (
        channel for channel in config.load(config_file).channels
        if channel.type == "telegram" and channel.transport == "mtproxy" and channel.token
    )


def _active_keys(config_file):
    return {_key(channel.token) for channel in _mtproxy_channels(config_file)}


def _destination_enabled(config_file, token, chat_id):
    for channel in _mtproxy_channels(config_file):
        if not channel.enable or channel.token != token:
            continue
        try:
            configured_id = mtproto.parse_chat_id(channel.chatid)
        except mtproto.MTProtoError:
            continue
        if configured_id == chat_id:
            return True
    return False


@contextmanager
def _lifecycle(config_file):
    path = config_file.with_name(LIFECYCLE_LOCK)
    marker = config_file.with_name(PURGING)
    try:
        with path.open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Purging("MTProxy sessions are being removed") from None
            # A waiter may still hold an fd for an inode removed by purge.
            if marker.exists() or not os.path.samestat(os.fstat(lock.fileno()), path.stat()):
                raise Purging("MTProxy sessions are being removed")
            yield
    except FileNotFoundError as exc:
        if exc.filename == str(path):
            raise SessionError("MTProxy session storage is unavailable") from None
        raise


@contextmanager
def _session_lock(state, key):
    locks = state / "locks"
    locks.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(locks / key, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        yield lock


def prune(config_file, state=STATE_DIRECTORY, *, deadline=None, strict=True):
    with _lifecycle(config_file):
        active = _active_keys(config_file)
        for directory in state.iterdir():
            if deadline is not None and time.monotonic() >= deadline:
                break
            key = directory.name
            if (key in active or not re.fullmatch(r"[0-9a-f]{64}", key)
                    or directory.is_symlink() or not directory.is_dir()):
                continue
            with _session_lock(state, key) as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                if key not in _active_keys(config_file):
                    try:
                        shutil.rmtree(directory)
                    except FileNotFoundError:
                        pass
                    except OSError:
                        if strict:
                            raise
                        try:
                            syslog.syslog(syslog.LOG_WARNING, "omv-notifier: could not remove an unused MTProxy session")
                        except OSError:
                            pass


@contextmanager
def open_session(config_file, token, chat_id, deadline, state=STATE_DIRECTORY):
    key = _key(token)
    with _lifecycle(config_file), _session_lock(state, key) as lock:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SessionTimeout("another MTProxy delivery is still running or the lock deadline expired")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(min(0.05, remaining))
        if config_file.with_name(PURGING).exists():
            raise Purging("MTProxy sessions are being removed")
        if not _destination_enabled(config_file, token, chat_id):
            raise SessionError("the MTProxy destination is no longer enabled in the applied configuration")
        directory = state / key
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or not directory.is_dir():
            raise SessionError("invalid MTProxy session directory")
        yield directory
