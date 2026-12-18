"""The Intune detail panels on a device page: which rows, worded how.

Rows that don't apply to the device's platform are left out (no IMEI on a
laptop, no BIOS on a phone); rows that apply but that Intune left blank say
"Not reported", so a blank is never mistaken for a "no". Rows read on demand
from Graph's beta endpoint (``live=True``) say "Loading…" until they arrive.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

from ithub.db.models import Asset, IntuneDevice, User
from ithub.domain.intune import (
    ARCHITECTURES,
    ENROLLMENT_TYPES,
    JOIN_TYPES,
    MANAGEMENT_AGENTS,
    OWNERSHIP,
    THREAT_STATES,
    graph_label,
    is_mobile,
    normalize_reported_mac,
)
from ithub.services.intune import HardwareStatus
from ithub.timeutil import utcnow

COMPLIANCE_STATES = {
    "compliant": ("Compliant", "green"),
    "noncompliant": ("Not compliant", "red"),
    "ingraceperiod": ("In grace period", "amber"),
    "conflict": ("Conflicting policies", "amber"),
    "error": ("Error", "red"),
    "configmanager": ("Managed by Configuration Manager", "grey"),
}

# Intune states that are a kind of "not compliant", worth naming precisely.
NOT_COMPLIANT_STATES = {"noncompliant", "ingraceperiod", "conflict", "error"}


def compliance(device: IntuneDevice) -> tuple[str, str]:
    """The device's compliance as a chip label and tone, or ``("", "")``.

    Entra's ``is_compliant`` flag is re-read on every sync, but Intune's
    ``compliance_state`` only weekly, so the flag decides and the state only
    adds detail when it agrees: a device that turned non-compliant yesterday
    must not still read "Compliant" here while the header says otherwise.
    """
    state = (device.compliance_state or "").lower()
    if device.is_compliant is True:
        return "Compliant", "green"
    if device.is_compliant is False:
        if state in NOT_COMPLIANT_STATES:
            return COMPLIANCE_STATES[state]
        return "Not compliant", "red"
    return COMPLIANCE_STATES.get(state, ("", ""))


# Which platforms a row applies to.
ALL, MOBILE, DESKTOP, NONE = "all", "mobile", "desktop", "none"


@dataclass
class Row:
    """One label/value pair in a panel.

    ``kind`` picks the rendering: ``text``, ``mono``, ``chip`` (with
    ``tone``), ``date`` (``when`` plus a relative ``sub``) or ``storage``
    (with ``meter``, the percentage used). ``check`` is an optional
    ``(tone, text)`` comparison with ITHub's own record, tone ``ok``/``warn``.
    """

    label: str
    value: str = ""
    kind: str = "text"
    sub: str = ""
    tone: str = ""
    when: datetime | None = None
    meter: int | None = None
    check: tuple[str, str] | None = None
    live: bool = False
    state: str = ""  # "", "missing" or "loading"


@dataclass
class SignInRow:
    """A user who signed in to the device recently, and who they are in ITHub."""

    name: str
    upn: str
    user_id: str
    last_signin_at: datetime | None
    is_primary: bool = False
    ithub_user: User | None = None
    is_owner: bool = False


@dataclass
class Panel:
    """A titled group of rows."""

    key: str
    title: str
    rows: list[Row] = field(default_factory=list)


@dataclass
class DeviceDetails:
    """Everything the detail panels show for one device."""

    panels: dict[str, Panel]
    owner_mismatch: tuple[str, str] | None = None
    # True/False when Intune's primary user could be compared with the owner.
    primary_is_owner: bool | None = None
    sign_ins: list[SignInRow] = field(default_factory=list)
    show_sign_ins: bool = False
    hardware: HardwareStatus = field(default_factory=HardwareStatus)
    reported: bool = False

    @property
    def pairs(self) -> list[list[Panel]]:
        """The non-empty panels, two by two, in reading order."""
        order = [("hardware", "network"), ("security", "enrollment")]
        result = []
        for keys in order:
            pair = [self.panels[k] for k in keys if self.panels[k].rows]
            if pair:
                result.append(pair)
        return result


# Formatting ------------------------------------------------------------------


def format_bytes(value: int | None) -> str:
    """Decimal gigabytes (or terabytes), as storage vendors and Intune count."""
    if value is None:
        return ""
    gigabytes = value / 1_000_000_000
    if gigabytes >= 1000:
        return f"{gigabytes / 1000:.1f} TB"
    return f"{gigabytes:.0f} GB" if gigabytes >= 10 else f"{gigabytes:.1f} GB"


def format_memory(value: int | None) -> str:
    """Memory in GB as people quote it (binary, rounded): 34359738368 → 32 GB."""
    if not value:
        return ""
    return f"{round(value / 2**30)} GB"


def relative_long(value: datetime | None, now: datetime | None = None) -> str:
    """``in 9 months``, ``1 year, 9 months ago``, ``today``."""
    if value is None:
        return ""
    now = now or utcnow()
    days = (value - now).days if value >= now else (now - value).days
    future = value >= now
    if days == 0:
        return "today"
    if days < 31:
        text = f"{days} day{'s' if days != 1 else ''}"
    else:
        months = round(days / 30.44)
        years, months = divmod(months, 12)
        parts = []
        if years:
            parts.append(f"{years} year{'s' if years != 1 else ''}")
        if months:
            parts.append(f"{months} month{'s' if months != 1 else ''}")
        text = ", ".join(parts)
    return f"in {text}" if future else f"{text} ago"


def _yes_no(value: bool | None) -> str:
    return "" if value is None else "Yes" if value else "No"


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


# Building --------------------------------------------------------------------


class _PanelBuilder:
    def __init__(self, mobile: bool, live_state: str) -> None:
        self._mobile = mobile
        self._live_state = live_state

    def applies(self, platforms: str) -> bool:
        if platforms == ALL:
            return True
        if platforms == NONE:
            return False
        return (platforms == MOBILE) == self._mobile

    def add(self, panel: Panel, row: Row, platforms: str = ALL) -> None:
        """Add ``row`` if it has a value, or say why not if it applies here."""
        if row.value or row.when is not None:
            panel.rows.append(row)
            return
        if not self.applies(platforms):
            return
        if row.live and self._live_state:
            row.state = self._live_state
        else:
            row.state = "missing"
        panel.rows.append(row)


def _live_state(status: HardwareStatus) -> str:
    """How rows read on demand look while there's no data for them."""
    if status.data is not None:
        return ""
    return "loading" if status.due else "missing"


def asset_macs(asset: Asset | None, mac_fields: Mapping[str, str]) -> dict[str, str]:
    """The asset's MAC addresses (normalized) and the field each is in."""
    if asset is None:
        return {}
    found = {}
    for key, label in mac_fields.items():
        mac = normalize_reported_mac(str(asset.custom_fields.get(key) or ""))
        if mac:
            found[mac] = label
    return found


def _mac_check(mac: str, macs: Mapping[str, str], other: str) -> tuple[str, str] | None:
    if not mac or not macs:
        return None
    if mac in macs:
        return ("ok", f"Matches the asset's {macs[mac]}")
    if other in macs:
        return None  # the device's other adapter matches; that's enough
    return ("warn", "Not a MAC address on the asset record")


def _same_user(user: User | None, *names: str) -> bool:
    if user is None:
        return False
    known = {user.email.casefold(), user.username.casefold()} - {""}
    return any(name and name.casefold() in known for name in names)


def build_details(
    device: IntuneDevice,
    *,
    asset: Asset | None,
    hardware: HardwareStatus,
    mac_fields: Mapping[str, str],
    users_by_name: Mapping[str, User],
    now: datetime | None = None,
) -> DeviceDetails:
    """Lay out the Intune detail panels for ``device``.

    ``mac_fields`` maps the keys of MAC address metadata fields to their
    labels; ``users_by_name`` maps lower-cased emails and usernames to ITHub
    users, for naming the people who signed in.
    """
    now = now or utcnow()
    mobile = is_mobile(device.operating_system)
    live = hardware.data or {}
    build = _PanelBuilder(mobile, _live_state(hardware))
    panels = {
        key: Panel(key, title)
        for key, title in (
            ("hardware", "Hardware"),
            ("network", "Network"),
            ("security", "Security"),
            ("enrollment", "Enrollment"),
        )
    }
    reported = device.details_checked_at is not None and bool(device.managed_device_id)

    # Hardware
    hw = panels["hardware"]
    build.add(hw, Row("Manufacturer", device.manufacturer))
    build.add(hw, Row("Model", device.model))
    total, free = device.storage_total_bytes, device.storage_free_bytes
    storage = Row("Storage", kind="storage")
    if total and free is not None and free <= total:
        used = total - free
        storage.value = f"{format_bytes(used)} used of {format_bytes(total)}"
        storage.meter = round(used * 100 / total)
    build.add(hw, storage, ALL if reported else NONE)
    build.add(
        hw,
        Row("Memory", format_memory(live.get("memory_bytes")), live=True),
        DESKTOP,
    )
    build.add(
        hw,
        Row(
            "Processor",
            graph_label(ARCHITECTURES, live.get("processor_architecture") or ""),
            live=True,
        ),
        DESKTOP,
    )
    edition = live.get("os_edition") or ""
    build_number = live.get("os_build") or ""
    build.add(
        hw,
        Row(
            "OS edition",
            edition,
            sub=f"Build {build_number}" if edition and build_number else "",
            live=True,
        ),
        DESKTOP,
    )
    build.add(hw, Row("BIOS", live.get("bios_version") or "", live=True), DESKTOP)
    battery = live.get("battery_health_percent")
    build.add(
        hw,
        Row("Battery health", f"{battery}%" if battery else "", live=True),
        NONE,
    )

    # Network
    macs = asset_macs(asset, mac_fields)
    net = panels["network"]
    wifi, ethernet = device.wifi_mac, device.ethernet_mac
    build.add(
        net,
        Row("Wi-Fi MAC", wifi, "mono", check=_mac_check(wifi, macs, ethernet)),
        ALL if reported else NONE,
    )
    build.add(
        net,
        Row("Ethernet MAC", ethernet, "mono", check=_mac_check(ethernet, macs, wifi)),
        NONE,
    )
    wired = [ip for ip in live.get("wired_ip_addresses") or [] if ip]
    build.add(
        net,
        Row(
            "IP address",
            live.get("ip_address") or "",
            "mono",
            sub=("Wired: " + ", ".join(wired)) if wired else "",
            live=True,
        ),
        DESKTOP,
    )
    build.add(net, Row("Subnet", live.get("subnet") or "", "mono", live=True), NONE)
    build.add(net, Row("Phone number", device.phone_number, "mono"), NONE)
    build.add(net, Row("IMEI", device.imei, "mono"), MOBILE if reported else NONE)
    build.add(net, Row("MEID", device.meid, "mono"), NONE)
    build.add(net, Row("Carrier", device.carrier), NONE)

    # Security
    sec = panels["security"]
    state = (device.compliance_state or "").lower()
    label, tone = compliance(device)
    build.add(
        sec,
        Row(
            "Compliance",
            label,
            "chip",
            tone=tone,
            sub=(
                f"Since {device.non_compliant_since.day} "
                f"{device.non_compliant_since:%b %Y}"
                if device.non_compliant_since
                else ""
            ),
        ),
    )
    if device.is_encrypted is not None:
        encrypted = Row(
            "Encryption",
            "Encrypted" if device.is_encrypted else "Not encrypted",
            "chip",
            tone="green" if device.is_encrypted else "red",
        )
    else:
        encrypted = Row("Encryption", kind="chip")
    build.add(sec, encrypted, ALL if reported else NONE)
    threat = THREAT_STATES.get(device.threat_state)
    build.add(
        sec,
        Row(
            "Threat level",
            threat[0] if threat else graph_label({}, device.threat_state),
            "chip",
            tone=threat[1] if threat else "grey",
        ),
        NONE,
    )
    tpm = live.get("tpm_version") or ""
    maker = live.get("tpm_manufacturer") or ""
    build.add(
        sec,
        Row("TPM", " · ".join(v for v in (tpm, maker) if v) if tpm else "", live=True),
        DESKTOP,
    )
    jailbroken = (device.jailbroken or "").lower()
    build.add(
        sec,
        Row(
            "Jailbroken",
            {"true": "Jailbroken", "false": "No"}.get(jailbroken, ""),
            "chip" if jailbroken == "true" else "text",
            tone="red",
        ),
        MOBILE if reported else NONE,
    )
    build.add(sec, Row("Supervised", _yes_no(device.is_supervised)), NONE)
    build.add(
        sec,
        Row(
            "Management certificate",
            "Expires" if device.cert_expires_at else "",
            "date",
            when=device.cert_expires_at,
            sub=relative_long(device.cert_expires_at, now),
        ),
        NONE,
    )
    if (
        device.grace_period_ends_at
        and device.is_compliant is not True
        and state in NOT_COMPLIANT_STATES
    ):
        build.add(
            sec,
            Row(
                "Grace period ends",
                kind="date",
                when=device.grace_period_ends_at,
                sub=relative_long(device.grace_period_ends_at, now),
            ),
        )

    # Enrollment
    enr = panels["enrollment"]
    build.add(
        enr,
        Row(
            "Enrolled",
            kind="date",
            when=device.enrolled_at,
            sub=relative_long(device.enrolled_at, now),
        ),
        ALL if reported else NONE,
    )
    build.add(
        enr,
        Row("Enrollment type", graph_label(ENROLLMENT_TYPES, device.enrollment_type)),
        ALL if reported else NONE,
    )
    build.add(
        enr,
        Row(
            "Join type", graph_label(JOIN_TYPES, live.get("join_type") or ""), live=True
        ),
        DESKTOP,
    )
    build.add(
        enr,
        Row("Autopilot", _yes_no(live.get("autopilot_enrolled")), live=True),
        NONE,
    )
    build.add(enr, Row("Ownership", graph_label(OWNERSHIP, device.ownership)), NONE)
    build.add(
        enr,
        Row("Managed by", graph_label(MANAGEMENT_AGENTS, device.management_agent)),
        NONE,
    )
    # Intune reports "Unknown" when no category is assigned.
    category = "" if device.category.lower() == "unknown" else device.category
    build.add(enr, Row("Device category", category), NONE)

    # Users
    owner = asset.owner if asset is not None else None
    primary_names = (device.primary_user, device.primary_user_email)
    mismatch = None
    primary_is_owner = None
    if owner is not None and device.primary_user and owner.email:
        primary_is_owner = _same_user(owner, *primary_names)
        if not primary_is_owner:
            intune_name = device.primary_user_name or device.primary_user
            mismatch = (intune_name, owner.display_name)

    sign_ins = []
    for entry in live.get("sign_ins") or []:
        upn = entry.get("upn") or ""
        user_id = entry.get("user_id") or ""
        is_primary = bool(user_id) and user_id == device.primary_user_id
        if is_primary and not upn:
            upn = device.primary_user
        name = entry.get("name") or (device.primary_user_name if is_primary else "")
        ithub_user = users_by_name.get(upn.casefold()) if upn else None
        sign_ins.append(
            SignInRow(
                name=name,
                upn=upn,
                user_id=user_id,
                last_signin_at=_parse_iso(entry.get("last_signin_at")),
                is_primary=is_primary,
                ithub_user=ithub_user,
                is_owner=owner is not None
                and ithub_user is not None
                and ithub_user.id == owner.id,
            )
        )

    return DeviceDetails(
        panels=panels,
        owner_mismatch=mismatch,
        primary_is_owner=primary_is_owner,
        sign_ins=sign_ins,
        show_sign_ins=not mobile and (bool(sign_ins) or hardware.due),
        hardware=hardware,
        reported=reported,
    )
