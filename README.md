# openmediavault-notifier

[![CI](https://github.com/ruia/openmediavault-notifier/actions/workflows/ci.yml/badge.svg)](https://github.com/ruia/openmediavault-notifier/actions/workflows/ci.yml)

Plugin for openmediavault 7 and 8 that forwards system notifications to
Discord, Slack, Telegram, ntfy and Gotify, and sends improved email messages.

Every notification openmediavault emits is classified, enriched and rendered
before delivery. A file system alert names the disk label, device, model and
the shared folders on it instead of a bare UUID:

```
storagecenter: Disk Media back under the space threshold (92.4% used)
Severity: info
Disk: Media
Device: /dev/sda1
Model: WDC WD40EFRX-68N32N0
Mount point: /srv/dev-disk-by-uuid-01fd2738-e207-4442-b826-a6ac1025953a
Shared folders: movies, tv
Event: Resource limit succeeded
Details: space usage test succeeded [current space usage = 92.4%]
```

## Features

- Channels: Discord, Slack, Telegram, ntfy, Gotify, Email (text + HTML).
- Per channel: enable, filter by [event type](#event-types), skip recovery
  events, sender name.
- Disk and share enrichment for file system and S.M.A.R.T. events.
- Optional replacement of the stock openmediavault emails.
- Retries for channels that can't be reached, up to five times within a day.
- Test button per channel.
- Python standard library only at runtime, no third-party modules. The
  optional Telegram MTProxy connection is the one exception, it uses a
  separately installed runtime.

## Requirements

- openmediavault 8.0.5-2 or later, or openmediavault 7.7.24-7, the last
  release of version 7. The first 8.0 releases drop all outgoing mail once
  email notifications are enabled after the installation.
- Email notifications enabled in System > Notification > Settings. The
  notification pipeline that feeds this plugin only runs when the mail
  system is active. You can keep an external SMTP server configured and still
  discard the stock emails, see Settings below.

## Install

Download the `.deb` from the [releases](https://github.com/ruia/openmediavault-notifier/releases)
page, copy it to the server and install it:

```
apt install ./openmediavault-notifier_8.3.0_all.deb
```

Then hard-reload the web interface (Ctrl+Shift+R). The web interface caches
its route table at start, a plugin page opened before a reload shows the
"Software Failure" 404 page.

System > Plugins lists the installed version. Its repository shows `/now`,
apt's name for packages installed from a file.

Upgrades use the same command with the newer file. Uninstalling from
System > Plugins or with `apt purge` restores stock email delivery and
removes the configuration.

## Configuration

System > Notification > Notifier.

### Channels

Create one channel per destination.

| Type | Fields |
|---|---|
| Discord | incoming webhook URL, optional sender name |
| Slack | incoming webhook URL, optional sender name |
| Telegram | bot token, chat id, connection (Bot API or MTProxy) |
| ntfy | server URL, topic, optional access token |
| Gotify | server URL, application token |
| Email | recipients (defaults to the notification settings addresses), optional sender name |

Common fields:

- Events: the [event types](#event-types) forwarded to this channel, empty
  means all.
- Skip recovery events: drop "back to normal" messages.
- Sender name: shown as the sender in Discord and Slack, used in the From
  header of emails. Defaults to the host name.

After saving, apply the pending configuration, then use the test button.

#### Telegram connection

- Bot API (HTTPS), the default: messages go to `api.telegram.org` over
  HTTPS. The chat ID can be numeric or an `@username`.
- MTProxy: for networks that block `api.telegram.org` but can reach a
  Telegram proxy. Besides the bot token and a numeric chat ID, it needs:
  - the proxy link as shared in Telegram, `https://t.me/proxy?…` or
    `tg://proxy?…`, with a simple, `dd` or `ee` (Fake TLS) secret
  - the API ID and API hash of an application registered at
    [my.telegram.org](https://my.telegram.org/apps)

For MTProxy, enter the full numeric chat ID, for example
`-1001234567890` for a channel. A numeric ID stays valid when a channel
changes its username and avoids rate-limited username lookups. If an MTProxy
channel was configured with an `@username`, replace it with the numeric ID,
then save and apply the configuration.

To find the ID of a private channel or a supergroup, copy the link of one of
its messages: for `https://t.me/c/1234567890/42` the chat ID is
`-1001234567890`, the number after `/c/` with `-100` in front. For any other
chat, send a message the bot can see, then look for `chat` and `id` in
`https://api.telegram.org/bot<token>/getUpdates`, opened from a network that
can reach it.

Saving checks the format of the link, the API ID, the API hash and the chat
id, not whether they work: use the test button for that. Switching a channel
back to the Bot API clears the three MTProxy fields.

Install the optional runtime as root on Debian 12 or 13 (amd64 or arm64):

```sh
apt install python3-venv
python3 -m venv /opt/openmediavault-notifier-mtproxy
/opt/openmediavault-notifier-mtproxy/bin/pip install --only-binary=:all: --require-hashes \
  -r /usr/share/openmediavault-notifier/requirements-mtproxy.txt
```

The pinned `python-telegram` wheels supply the native TDLib library. It
runs as `openmediavault-notify` with access to the notifier's settings.
Give the bot permission to post in the destination, then save, apply and
test the channel. Start the bot first if you are sending to a private chat.

Bot sessions persist across deliveries under
`/var/lib/openmediavault-notifier`, accessible to the notification user
and root. Applying the configuration and starting the helper remove
unused sessions when their locks are free. Apply reports cleanup errors.
If deleting an unused session fails during delivery, the helper logs a
warning and continues with the current notification. Purging the plugin waits
for active helpers to finish, then deletes the sessions and plugin settings.

After upgrading the plugin, rerun the `pip install` command to apply the
new pins. To remove the runtime, switch configured MTProxy channels to
Bot API or remove the channels, apply the changes, then remove
`/opt/openmediavault-notifier-mtproxy`. The runtime directory is managed
by the administrator.

The bot token, API hash and proxy secret reach the helper on stdin.
The plugin masks these values in the helper's error message. The proxy cannot
read the messages or the bot token, it only forwards Telegram's encrypted
traffic.

### Event types

| Type | Messages |
|---|---|
| Monitoring: file systems | space usage, missing mount points |
| Monitoring: CPU, memory, load | resource limits of the system |
| Monitoring: services | services that stopped or came back |
| S.M.A.R.T. | disk health and temperature |
| RAID | mdadm arrays |
| ZFS pools | scrub, resilver, device faults |
| Hardware alerts | NVIDIA GPU, standby system disk |
| Package updates | available updates, unattended upgrades |
| Scheduled tasks | openmediavault's own tasks, ClamAV scans, USB backups, anything run by cron |
| Backup and plugin jobs | SnapRAID, restic, Anacron, ZFS and Bcachefs jobs |
| Authentication | logins, locked users |
| Fail2ban | bans, started and stopped jails |
| System | reboot required, pending changes, UPS, certificates, viruses, I/O errors |
| Other | everything else |

A scheduled task is shown as failed when its email reports the failure. That
needs the task's option to send an email only on errors, which openmediavault
7 doesn't have.

### Settings

- Enabled: global switch.
- Replace openmediavault emails: discards the stock emails to the primary
  and secondary addresses of the notification settings through the Postfix
  transport map `/etc/postfix/notifier_transport`, which the plugin adds to
  `OMV_POSTFIX_MAIN_TRANSPORT_MAPS` on install. Mail to other addresses, for
  example to users, is still delivered. Keep an Email channel to receive the
  improved emails. Requires an external SMTP server in the notification
  settings, mails sent through a local Postfix would be discarded too.
- Retry failed deliveries: on by default. When a channel can't be reached,
  the delivery is tried again up to five times within 24 hours, see
  [Retries](#retries). Turned off, each channel gets a single attempt and a
  failure is only logged.
- Forward sign-in codes to chat: off by default. The email two-factor plugin
  sends its one-time codes by email, and anyone who can read a channel could
  use them. Turned off, only Email channels get these messages.
- Web interface URL: optional link added to notifications.

## How it works

openmediavault hands a copy of every outgoing notification email to the
scripts in `/usr/share/openmediavault/notification/sink.d/`. This plugin
installs one that runs `omv-notifier dispatch`, which:

1. reads `/etc/openmediavault-notifier/config.json`, rendered by the Salt
   state on every apply (channels, SMTP settings, mount points, shared folders)
2. classifies the message by subject and body into an event class and severity
3. enriches file system and disk events with `lsblk` output and the shared
   folder configuration
4. renders a title, plain text and HTML body
5. delivers to every enabled channel whose event filter matches, all at the
   same time, so a slow channel doesn't hold up the others

The sink runs as the unprivileged `openmediavault-notify` user, uses short
network timeouts and always exits 0 so mail delivery is never affected.

### Retries

With "Retry failed deliveries" on, dispatch writes each delivery to the queue
`/var/lib/openmediavault-notifier/queue.sqlite` before sending it, and
removes it once the channel accepted the message. If a channel can't be
reached (a timeout, a refused connection, HTTP 408, 429 or 5xx, an SMTP 4xx
reply, a temporary MTProxy failure), the delivery stays queued. The timer
`openmediavault-notifier-retry.timer` checks the queue every 5 minutes and
tries again 5 minutes, 15 minutes, 1 hour, 4 hours and 12 hours after the
previous attempt, then logs that it gave up. A message sent late has the
time of the event in its title, for example `(from 03:00)`.

- Errors that won't fix themselves, such as a wrong token, a deleted chat or
  a rejected address, are logged once and not retried.
- Each retry uses the current channel settings. Deleting or disabling a
  channel drops its queued deliveries, turning retries off drops the queue.
- If a channel accepted a message but the answer was lost, the retry can
  deliver it a second time.
- The test button always makes a single attempt.

## Troubleshooting

```
journalctl -t omv-notifier -n 50          # delivery log
omv-notifier events                       # known event classes

# same as the test button
runuser -u openmediavault-notify -- omv-notifier test <channel uuid>
```

Channel uuids are in the datatable row (edit URL).

Retries are logged to the same journal. To send the deliveries that are due
without waiting for the timer, run
`systemctl start openmediavault-notifier-retry.service`. It runs as
`openmediavault-notify`. `omv-notifier retry` refuses to run as root, because
the files it would create would lock the notification user out of the queue.

## Development

```
make test    # unit tests (python3 -m unittest)
make lint    # compile check, php -l, JSON and YAML validation
make build   # dpkg-buildpackage, writes ../openmediavault-notifier_<version>_all.deb
```

Build dependencies: `debhelper`, `dpkg-dev`, `fakeroot`, `make`, `python3`.
Lint additionally uses `php-cli` and `python3-yaml`.

Layout follows the omv-extras plugin conventions:

```
debian/                                  packaging, maintainer scripts, changelog
srv/salt/omv/deploy/notifier/            Salt state rendering the runtime config
usr/share/openmediavault/confdb/         config database creation and migrations
usr/share/openmediavault/datamodels/     config and RPC schemas
usr/share/openmediavault/engined/        PHP module (listeners) and RPC service
usr/share/openmediavault/notification/   sink script
usr/share/openmediavault/workbench/      navigation, routes and pages (YAML)
usr/share/openmediavault-notifier/       Python package
usr/sbin/omv-notifier                    command line entry point
tests/                                   unit tests
```

### Versioning

The version lives in `debian/changelog` and follows the omv-extras scheme:
the first number is the newest openmediavault major release it supports, so
`8.x.y` is for openmediavault 8. The same package also installs on
openmediavault 7. Every release adds a changelog entry with a higher version,
apt only upgrades when the version increases. Configuration migrations in
`confdb/migrations.d/` are named after the version that introduces them and
run when upgrading from that version or an older one. One that must not run
again on the next upgrade gets an `rc1` suffix, `8.3.0rc1` for a change
released in 8.3.0. Tagging `v<version>` on GitHub
builds the package and attaches it to a release, with the changelog entry as
the release notes.

### MTProxy helper

Telegram channels with the MTProxy connection hand the message to
`usr/share/openmediavault-notifier/omvnotifier/mtproxy_helper.py`, run as
`/opt/openmediavault-notifier-mtproxy/bin/python3 -I <helper>` by the
notification user. The helper:

- reads one JSON object on stdin: `api_id` (number), `api_hash`,
  `bot_token`, `chat_id` (a numeric ID encoded as a string, such as
  `"-1001234567890"`), `proxy` (`server`, `port` as a number, `secret` in hex)
  and `text`
- exits 0 once Telegram confirmed the message
- exits 75 (`EX_TEMPFAIL`) on a session lock timeout, an unfinished purge, a
  proxy name that cannot be resolved, a delivery deadline or a TDLib
  timeout, rate limit or server error (408, 429 or 5xx).
  An unreachable proxy can cause the login deadline to expire. The plugin
  retries these deliveries, see [Retries](#retries)
- exits 1 for other handled failures, including invalid credentials,
  a missing chat or insufficient permissions
- reports the reason on the last line of stderr. The plugin masks the
  bot token, API hash and proxy secret
- can reauthorize a revoked session once before attempting to send the
  message
- refuses to run as root, because the session files it would create would
  lock the notification user out

Deliveries of the same bot share a session and take turns, each waits up to
15 seconds for the one before it. The helper sends once. If confirmation
times out, Telegram may already have delivered the message, and the retry can
deliver it a second time. The plugin stops the helper after 30 seconds,
including the wait for the session, and retries that delivery too.

`omvnotifier/mtproto.py` checks the format of the settings before the helper
starts, so the helper receives a well-formed request. Whether the proxy, the
credentials and the chat work is only known once the helper tries them.

### Roadmap

- Editable message templates per event class.
- Avatar for Discord and Slack.
- Translations.

## Credits

Telegram MTProxy support was proposed and first built by
[ddark008](https://github.com/ddark008) in
[#3](https://github.com/ruia/openmediavault-notifier/issues/3). The plugin
uses their TDLib helper, proxy link parser and settings checks.

## License

GPL-3.0-or-later, see [LICENSE](LICENSE).
