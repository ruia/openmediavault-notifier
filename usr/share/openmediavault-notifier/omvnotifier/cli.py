import argparse
import json
import logging
import logging.handlers
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from . import channels, enrich, message, mtproto, mtproxy_sessions, render, retries
from . import config as config_module

LOG = logging.getLogger("omv-notifier")
SYSLOG_SOCKET = "/dev/log"
RETRY_SERVICE = "openmediavault-notifier-retry.service"
RETRY_WORKERS = 8
_OWN_MESSAGE = re.compile(r"\A--={15}\d+==\n(?:[^\n]+\n)*?X-OMV-Notifier: 1\n")


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging(to_stderr=args.command not in ("dispatch", "retry"))
    try:
        return args.func(args)
    except Exception:  # noqa: BLE001 - last line of defence, must never break mail delivery
        LOG.exception("unhandled error in %s", args.command)
        return 0 if args.command == "dispatch" else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="omv-notifier",
        description="Forward openmediavault notifications to chat services and email.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    dispatch = subparsers.add_parser("dispatch", help="Notification sink entry point.")
    dispatch.add_argument("message_file")
    dispatch.add_argument("sender", nargs="?", default="")
    dispatch.add_argument("recipient", nargs="*")
    dispatch.set_defaults(func=cmd_dispatch)

    test = subparsers.add_parser("test", help="Send a test notification to a channel.")
    test.add_argument("uuid")
    test.set_defaults(func=cmd_test)

    retry = subparsers.add_parser("retry", help="Send the failed deliveries that are due again.")
    retry.set_defaults(func=cmd_retry)

    events = subparsers.add_parser("events", help="Print the known event classes as JSON.")
    events.set_defaults(func=cmd_events)

    check_mtproxy = subparsers.add_parser(
        "check-mtproxy", help="Validate Telegram MTProxy settings given as JSON on stdin."
    )
    check_mtproxy.set_defaults(func=cmd_check_mtproxy)

    prune_mtproxy = subparsers.add_parser(
        "prune-mtproxy-sessions", help="Remove unused Telegram MTProxy sessions."
    )
    prune_mtproxy.set_defaults(func=cmd_prune_mtproxy_sessions)
    return parser


def setup_logging(to_stderr: bool) -> None:
    LOG.setLevel(logging.INFO)
    LOG.handlers.clear()
    if os.path.exists(SYSLOG_SOCKET):
        handler = logging.handlers.SysLogHandler(
            address=SYSLOG_SOCKET, facility=logging.handlers.SysLogHandler.LOG_DAEMON
        )
        handler.ident = "omv-notifier: "
        handler.setFormatter(logging.Formatter("%(message)s"))
        LOG.addHandler(handler)
    if to_stderr or not LOG.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        LOG.addHandler(handler)


def cmd_dispatch(args) -> int:
    try:
        config = config_module.load()
    except config_module.ConfigError as exc:
        LOG.error("%s", exc)
        return 0
    if not config.enable:
        return 0
    subject = os.environ.get("OMV_NOTIFICATION_SUBJECT", "")
    date = os.environ.get("OMV_NOTIFICATION_DATE", "")
    try:
        with open(args.message_file, encoding="utf-8", errors="replace") as handle:
            body = handle.read()
    except OSError as exc:
        LOG.error("cannot read message file %s: %s", args.message_file, exc)
        return 0
    if _OWN_MESSAGE.match(body):
        LOG.info("ignoring message sent by omv-notifier itself (%s)", subject)
        return 0
    recipients = tuple(
        part.strip() for item in args.recipient for part in item.split(",") if part.strip()
    )
    notification = message.classify(
        subject, body, hostname=config.hostname, sender=args.sender,
        recipients=recipients, date=date,
    )
    targets = [
        channel for channel in config.channels
        if channel.accepts(notification.event, notification.recovery)
    ]
    if message.is_sign_in_code(notification) and not config.signincodes:
        targets = [channel for channel in targets if channel.type == "email"]
    if not targets:
        LOG.info("no channel accepts event '%s' (%s)", notification.event, notification.subject)
        return 0
    notification = enriched(notification, config)
    rendered = render.render(notification, config)
    pending = enqueue(config, targets, notification.event, rendered)
    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        list(pool.map(
            lambda channel: deliver_to(channel, notification.event, rendered, config, pending.get(channel.uuid)),
            targets,
        ))
    return 0


def enqueue(config, targets, event, rendered) -> dict:
    if not config.retry:
        return {}
    try:
        queue = retries.Queue(retries.queue_path())
        return queue.add([channel.uuid for channel in targets], event, rendered, time.time())
    except retries.QueueError as exc:
        LOG.error("%s, sending without retries", exc)
        return {}


def deliver_to(channel, event, rendered, config, pending=None) -> None:
    try:
        channels.deliver(channel, rendered, config)
    except channels.DeliveryError as exc:
        failed(channel, exc, pending)
    except Exception:  # noqa: BLE001 - one broken channel must not keep the alert from the others
        LOG.exception("channel '%s' (%s): unexpected error", channel.name, channel.type)
        forget(pending)
    else:
        attempt = f" on attempt {pending.attempts + 1}" if pending and pending.attempts else ""
        LOG.info("delivered '%s' event to channel '%s'%s", event, channel.name, attempt)
        forget(pending)


def failed(channel, exc, pending) -> None:
    reason = f"channel '{channel.name}' ({channel.type}): {exc}"
    if pending is None or not isinstance(exc, channels.TemporaryError):
        LOG.error("%s", reason)
        forget(pending)
        return
    try:
        delay = pending.postpone(time.time())
    except retries.QueueError as queue_error:
        LOG.error("%s, cannot queue a retry: %s", reason, queue_error)
        return
    if delay is None:
        LOG.error("%s, gave up after %d attempts", reason, pending.attempts + 1)
    else:
        LOG.warning("%s, retrying in %s", reason, duration(delay))


def forget(pending) -> None:
    if pending is None:
        return
    try:
        pending.done()
    except retries.QueueError as exc:
        LOG.error("%s, this delivery may be sent again", exc)


def duration(seconds: int) -> str:
    if seconds < 3600:
        return f"{seconds // 60} minutes"
    hours = seconds // 3600
    return "1 hour" if hours == 1 else f"{hours} hours"


def cmd_retry(args) -> int:
    if os.geteuid() == 0:
        print(f"omv-notifier retry must run as openmediavault-notify, use 'systemctl start {RETRY_SERVICE}'",
              file=sys.stderr)
        return 1
    try:
        config = config_module.load()
    except config_module.ConfigError as exc:
        LOG.error("%s", exc)
        return 1
    queue = retries.Queue(retries.queue_path())
    if not queue.path.exists():
        return 0
    try:
        if not (config.enable and config.retry):
            dropped = queue.clear()
            if dropped:
                LOG.info("notifications or retries are turned off, dropped %d queued deliveries", dropped)
            return 0
        due = queue.claim_due(time.time())
    except retries.QueueError as exc:
        LOG.error("%s", exc)
        return 1
    if due:
        with ThreadPoolExecutor(max_workers=min(len(due), RETRY_WORKERS)) as pool:
            list(pool.map(lambda pending: send_again(pending, config), due))
    return 0


def send_again(pending, config) -> None:
    channel = config.channel(pending.channel)
    if channel is None or not channel.enable:
        LOG.info("dropped a queued '%s' event, its channel was removed or disabled", pending.event)
        forget(pending)
        return
    rendered = render.with_event_time(pending.rendered, pending.created, time.time())
    deliver_to(channel, pending.event, rendered, config, pending)


def cmd_test(args) -> int:
    try:
        config = config_module.load()
    except config_module.ConfigError as exc:
        print(exc, file=sys.stderr)
        return 1
    channel = config.channel(args.uuid)
    if channel is None:
        print(f"channel '{args.uuid}' not found in the deployed configuration", file=sys.stderr)
        return 1
    if not channel.enable:
        print(f"channel '{channel.name}' is disabled, enable it and apply the configuration first",
              file=sys.stderr)
        return 1
    rendered = render.render(message.test_notification(config.fqdn), config)
    try:
        channels.deliver(channel, rendered, config)
    except channels.DeliveryError as exc:
        print(f"channel '{channel.name}' ({channel.type}): {exc}", file=sys.stderr)
        return 1
    print(f"Test notification sent to '{channel.name}' ({channel.type}).")
    return 0


def cmd_events(args) -> int:
    print(json.dumps([{"value": key, "text": title} for key, title in message.EVENT_CLASSES]))
    return 0


def cmd_check_mtproxy(args) -> int:
    settings = json.load(sys.stdin)
    try:
        mtproto.check(settings["mtproxy"], settings["apiid"], settings["apihash"], settings["chatid"])
    except mtproto.MTProtoError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


def cmd_prune_mtproxy_sessions(args) -> int:
    if os.geteuid() == 0:
        print("omv-notifier prune-mtproxy-sessions must run as openmediavault-notify, use"
              " 'runuser -u openmediavault-notify -- omv-notifier prune-mtproxy-sessions'", file=sys.stderr)
        return 1
    try:
        mtproxy_sessions.prune(config_module.config_path(), mtproxy_sessions.STATE_DIRECTORY)
    except mtproxy_sessions.Purging:
        return 0
    except (mtproxy_sessions.SessionError, config_module.ConfigError, OSError) as exc:
        LOG.error("cannot clean MTProxy sessions: %s", exc)
        return 1
    return 0


def enriched(notification, config):
    if notification.event not in enrich.ENRICHED_EVENTS:
        return notification
    try:
        devices = enrich.list_block_devices()
    except enrich.EnrichError as exc:
        LOG.warning("block device lookup failed, sending without disk details: %s", exc)
        devices = []
    return enrich.enrich(notification, config, devices)
