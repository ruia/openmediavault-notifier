import re
from dataclasses import dataclass, field
from email.policy import default as _email_policy

EVENT_CLASSES = (
    ("monit-filesystem", "Monitoring: file systems"),
    ("monit-resource", "Monitoring: CPU, memory, load"),
    ("monit-process", "Monitoring: services"),
    ("smart", "S.M.A.R.T."),
    ("mdadm", "RAID"),
    ("zfs", "ZFS pools"),
    ("hardware", "Hardware alerts"),
    ("updates", "Package updates"),
    ("cron", "Scheduled tasks"),
    ("jobs", "Backup and plugin jobs"),
    ("auth", "Authentication"),
    ("fail2ban", "Fail2ban"),
    ("system", "System"),
    ("unknown", "Other"),
)
EVENT_TITLES = dict(EVENT_CLASSES)
SEVERITIES = ("info", "warning", "critical")


@dataclass(frozen=True)
class Notification:
    subject: str
    body: str
    sender: str = ""
    recipients: tuple = ()
    date: str = ""
    event: str = "unknown"
    severity: str = "info"
    recovery: bool = False
    fields: dict = field(default_factory=dict)


_MONIT_SUBJECT = re.compile(r"^Monitoring (?P<action>\S+) -- (?P<event>.+) (?P<service>\S+)$")
_MONIT_FIELD = re.compile(r"^(Host|Date|Service|Event|Description):[ \t]*(.*)$", re.MULTILINE)
_MONIT_ACTION = re.compile(r"^This triggered the monitoring system to:[ \t]*(.*)$", re.MULTILINE)
_MONIT_RECOVERY = re.compile(r"succeeded|recover|^exists$|accessible|passed", re.IGNORECASE)
_SMART_SUBJECT = re.compile(
    r"^SMART (?:error|warning|notice) \((?P<type>[^)]+)\) detected on host:\s*(?P<host>\S+)",
    re.IGNORECASE,
)
_SMART_DEVICE = re.compile(r"^Device:\s*(?P<device>/dev/[^\s,]+)", re.MULTILINE)
_SMART_INFO = re.compile(r"^Device info:\s*\n(?P<info>.+)$", re.MULTILINE)
_MDADM_SUBJECT = re.compile(r"^(?P<event>[A-Za-z]+) event on (?P<device>/dev/[^:\s]+):(?P<host>\S+)$")
_UPDATES_SUBJECT = re.compile(r"^(?:(?P<count>\d+) package update\(s\) available|No package updates available)$")
_FAIL2BAN_SUBJECT = re.compile(r"^\[Fail2Ban\] ")
_ZFS_SUBJECT = re.compile(r"^ZFS (?:device fault|(?P<event>[a-z_.]+) (?:event|(?P<error>error)))\b.* on \S+$")
_ZFS_DATA_LOSS = re.compile(r"^errors: (?!No known data errors)|^ *scan: .* with [1-9]\d* errors", re.MULTILINE)
_ZFS_SCRUB_TROUBLE = re.compile(r"^ *state: (?!ONLINE)|^ *scan: scrub repaired (?!0B? )", re.MULTILINE)
_CRON_SUBJECT = re.compile(r"^Cron(?:\s*-\s*(?P<name>.+)|\s*<.*)?$")
_CRON_FAILED_SUFFIX = re.compile(r"\s*\(failed\)$")
_CLAMAV_SCAN_SUBJECT = re.compile(r"^ClamAV(?: - (?P<name>.+))?$")
_EXIT_STATUS = re.compile(r"^Exit status: [1-9]\d*\s*\Z", re.MULTILINE)
_JOB_SUBJECT = re.compile(
    r"^(?:Anacron - |Anacron job '|restic (?:backup|restore test|repository check|retention policy)(?:: |$)"
    r"|(?:ZFS|Bcachefs) (?:Snapshot|Scrub|Replication)(?: - |$))"
)
_SNAPRAID_SUBJECT = re.compile(r"^(?:SnapRAID - |\[(?:COMPLETED|WARNING|SEVERE WARNING)\] .*\bSnapRAID\b)")
_SNAPRAID_CRITICAL = re.compile(r"^(?:SnapRAID - ERROR|\[SEVERE WARNING\])")
_SNAPRAID_WARNING = re.compile(r"^(?:SnapRAID - WARNING|\[WARNING\])")
_USBBACKUP_SUBJECT = re.compile(
    r"^USB Backup \(shared folder=(?P<folder>.*), device=(?P<device>[^)]*)\)(?: - (?P<name>.+))?$"
)
_LISTCHANGES_SUBJECT = re.compile(r"^apt-listchanges: (?:news|changelogs) for \S+$")
_UNATTENDED_SUBJECT = re.compile(
    r"^(?P<flags>(?:\[[^\]]*\])*)\s*unattended-upgrades result for (?P<host>\S+): (?P<result>SUCCESS|FAILURE)$"
)
_IO_ERROR_SUBJECT = re.compile(r"^I/O error detected on device '(?P<device>[^']+)'$")
_VIRUS_SUBJECT = re.compile(r"^VIRUS ALERT: ")
_NVIDIA_SUBJECT = re.compile(r"^\[\S+\] NVIDIA (?:GPU|driver)\b")
_NVIDIA_RECOVERY = re.compile(r"back to normal|responding again")
# openmediavault passes on the first line of a subject only, and this plugin
# wraps long ones, sometimes right after "Subject:".
_NVIDIA_SIGNATURE = "\n-- \nopenmediavault-nvidiamanagement"
_STANDBY_BOOT_SUBJECT = re.compile(r"^\S+ is (?:running from its STANDBY|STILL running from its standby) system disk$")
_STANDBY_SUBJECT = re.compile(
    r"^(?:\S+: (?:standby copies are PAUSED|NOTHING was copied: |copying the system disk to the standby FAILED"
    r"|the standby system disk is out of date)|\[\S+\] os-clone: )"
)
_AUTH_SUBJECT = re.compile(
    r"locked users|log ?in|sudo|unauthori[sz]ed|two.factor|\b2fa\b|authentication|one.time password",
    re.IGNORECASE,
)
_SYSTEM_SUBJECTS = (
    (re.compile(r"errors were detected", re.IGNORECASE), "critical"),
    (re.compile(r"certificate expires", re.IGNORECASE), "warning"),
    (re.compile(r"reboot required", re.IGNORECASE), "warning"),
    (re.compile(r"pending configuration", re.IGNORECASE), "info"),
    (re.compile(r"scrub report", re.IGNORECASE), "info"),
    (re.compile(r"test message from", re.IGNORECASE), "info"),
)
_SIGN_IN_CODE_SUBJECT = "Your sign-in verification code"
_UPS_SUBJECT = re.compile(r"\bUPS\b")
_UPS_RECOVERY = re.compile(r"running on line power|communications with the UPS .* are established", re.IGNORECASE)
_UPS_CRITICAL = re.compile(
    r"low battery|forced shutdown|shutdown imminent|being shutdown|shutdown proceeding|shutdown impossible",
    re.IGNORECASE,
)
_SMART_WARNING_TYPES = {"temperature", "temperaturechanged"}
_SMART_INFO_TYPES = {"emailtest"}
_MDADM_CRITICAL = {"fail", "failspare", "degradedarray", "sparesmissing", "devicedisappeared"}
_MDADM_INFO = {"rebuildfinished", "newarray", "movespare", "spareactive", "testmessage", "rebuildstarted"}
_MDADM_RECOVERY = {"rebuildfinished", "spareactive"}


def classify(subject, body, *, hostname="", sender="", recipients=(), date="") -> Notification:
    clean_subject = decode_subject(subject).strip()
    body = body or ""
    for matcher in _MATCHERS:
        result = matcher(clean_subject, body, hostname)
        if result:
            event, severity, recovery, fields = result
            break
    else:
        event, severity, recovery, fields = "unknown", "info", False, {}
    return Notification(
        subject=clean_subject,
        body=body,
        sender=sender,
        recipients=tuple(recipients),
        date=date,
        event=event,
        severity=severity,
        recovery=recovery,
        fields=fields,
    )


def is_sign_in_code(notification: Notification) -> bool:
    return notification.subject == _SIGN_IN_CODE_SUBJECT


def decode_subject(subject) -> str:
    first_line = (subject or "").split("\n", 1)[0]
    decoded = str(_email_policy.header_factory("subject", first_line))
    return " ".join(decoded.split())


def test_notification(fqdn: str) -> Notification:
    return Notification(
        subject="Test notification",
        body=f"This is a test notification sent by openmediavault-notifier on {fqdn}.",
        event="system",
        severity="info",
        fields={"host": fqdn},
    )


def _classify_monit(subject, body, hostname):
    match = _MONIT_SUBJECT.match(subject)
    if not match:
        return None
    fields = {key.lower(): value.strip() for key, value in _MONIT_FIELD.findall(body)}
    action = _MONIT_ACTION.search(body)
    fields["action"] = action.group(1).strip() if action else match.group("action")
    fields.setdefault("service", match.group("service"))
    fields.setdefault("event", match.group("event"))
    service = fields["service"]
    event_name = fields["event"]
    recovery = bool(_MONIT_RECOVERY.search(event_name))
    if service == "rootfs" or service.startswith(("filesystem", "mountpoint")):
        event, severity = "monit-filesystem", "info" if recovery else "warning"
    elif hostname and service.split(".", 1)[0].lower() == hostname.lower():
        event, severity = "monit-resource", "info" if recovery else "warning"
    elif event_name.startswith("Resource limit"):
        event, severity = "monit-process", "info" if recovery else "warning"
    else:
        event, severity = "monit-process", "info" if recovery else "critical"
    fields.pop("date", None)
    return event, severity, recovery, _non_empty(fields)


def _classify_smart(subject, body, hostname):
    match = _SMART_SUBJECT.match(subject)
    if not match:
        return None
    fields = {"type": match.group("type"), "host": match.group("host")}
    device = _SMART_DEVICE.search(body)
    if device:
        fields["device"] = device.group("device")
    info = _SMART_INFO.search(body)
    if info:
        fields["deviceinfo"] = info.group("info").strip()
    failure_type = fields["type"].lower()
    if failure_type in _SMART_INFO_TYPES:
        severity = "info"
    elif failure_type in _SMART_WARNING_TYPES:
        severity = "warning"
    else:
        severity = "critical"
    return "smart", severity, False, fields


def _classify_mdadm(subject, body, hostname):
    match = _MDADM_SUBJECT.match(subject)
    if not match:
        return None
    event_name = match.group("event")
    key = event_name.lower()
    if key in _MDADM_CRITICAL:
        severity = "critical"
    elif key in _MDADM_INFO:
        severity = "info"
    else:
        severity = "warning"
    fields = {"event": event_name, "device": match.group("device"), "host": match.group("host")}
    return "mdadm", severity, key in _MDADM_RECOVERY, fields


def _classify_updates(subject, body, hostname):
    match = _UPDATES_SUBJECT.match(subject)
    if match:
        return "updates", "info", False, {"count": match.group("count") or "0"}
    if _LISTCHANGES_SUBJECT.match(subject):
        return "updates", "info", False, {}
    match = _UNATTENDED_SUBJECT.match(subject)
    if match:
        failed = match.group("result") == "FAILURE"
        severity = "warning" if failed or match.group("flags") else "info"
        return "updates", severity, False, {"host": match.group("host")}
    return None


def _classify_fail2ban(subject, body, hostname):
    if not _FAIL2BAN_SUBJECT.match(subject):
        return None
    return "fail2ban", "info", False, {}


def _classify_zfs(subject, body, hostname):
    match = _ZFS_SUBJECT.match(subject)
    if not match:
        return None
    event = match.group("event")
    if event is None or match.group("error"):
        severity = "critical"
    elif _ZFS_DATA_LOSS.search(body) or (event == "scrub_finish" and _ZFS_SCRUB_TROUBLE.search(body)):
        severity = "warning"
    else:
        severity = "info"
    return "zfs", severity, False, {}


def _classify_cron(subject, body, hostname):
    task, failed = _CRON_FAILED_SUFFIX.subn("", subject)
    severity = "warning" if failed or _EXIT_STATUS.search(body) else "info"
    match = _CRON_SUBJECT.match(task) or _CLAMAV_SCAN_SUBJECT.match(task)
    if match:
        name = (match.group("name") or "").strip()
        return "cron", severity, False, _non_empty({"name": name})
    match = _USBBACKUP_SUBJECT.match(subject)
    if match:
        name = (match.group("name") or "").strip() or f"USB backup of {match.group('folder')}"
        return "cron", severity, False, {"name": name, "device": match.group("device")}
    return None


def _classify_jobs(subject, body, hostname):
    if _JOB_SUBJECT.match(subject):
        return "jobs", "info", False, {}
    if not _SNAPRAID_SUBJECT.match(subject):
        return None
    if _SNAPRAID_CRITICAL.match(subject):
        return "jobs", "critical", False, {}
    return "jobs", "warning" if _SNAPRAID_WARNING.match(subject) else "info", False, {}


def _classify_hardware(subject, body, hostname):
    if _STANDBY_BOOT_SUBJECT.match(subject):
        return "hardware", "critical", False, {}
    if _STANDBY_SUBJECT.match(subject):
        return "hardware", "warning", False, {}
    if _NVIDIA_SUBJECT.match(subject) or (not subject and body.rstrip().endswith(_NVIDIA_SIGNATURE)):
        recovery = bool(_NVIDIA_RECOVERY.search(subject))
        return "hardware", "info" if recovery else "warning", recovery, {}
    return None


def _classify_alerts(subject, body, hostname):
    match = _IO_ERROR_SUBJECT.match(subject)
    if match:
        return "system", "critical", False, {"device": f"/dev/{match.group('device')}"}
    if _VIRUS_SUBJECT.match(subject):
        return "system", "critical", False, {}
    return None


def _classify_ups(subject, body, hostname):
    if not _UPS_SUBJECT.search(subject):
        return None
    if _UPS_RECOVERY.search(body):
        return "system", "info", True, {}
    if _UPS_CRITICAL.search(body):
        return "system", "critical", False, {}
    return "system", "warning", False, {}


def _classify_auth(subject, body, hostname):
    if not _AUTH_SUBJECT.search(subject):
        return None
    return "auth", "warning", False, {}


def _classify_system(subject, body, hostname):
    for pattern, severity in _SYSTEM_SUBJECTS:
        if pattern.search(subject):
            return "system", severity, False, {}
    return None


def _non_empty(fields: dict) -> dict:
    return {key: value for key, value in fields.items() if value}


_MATCHERS = (
    _classify_monit,
    _classify_smart,
    _classify_mdadm,
    _classify_updates,
    _classify_fail2ban,
    _classify_zfs,
    _classify_cron,
    _classify_jobs,
    _classify_hardware,
    _classify_alerts,
    _classify_ups,
    _classify_auth,
    _classify_system,
)
