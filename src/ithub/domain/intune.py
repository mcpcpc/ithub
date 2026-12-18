"""Intune fleet rules: serial matching, exemption reasons and device states."""

import re
from datetime import datetime, timedelta
from enum import StrEnum

from ithub.domain.metadata import normalize_mac

# Placeholder serials that firmware ships when the OEM didn't set one. They
# are shared by unrelated machines, so they must never link a device.
_JUNK_SERIALS = frozenset(
    {
        "",
        "0",
        "00000000",
        "0123456789",
        "123456789",
        "1234567890",
        "DEFAULT",
        "DEFAULT STRING",
        "NONE",
        "N/A",
        "NA",
        "NOT APPLICABLE",
        "NOT SPECIFIED",
        "O.E.M.",
        "OEM",
        "SYSTEM SERIAL NUMBER",
        "TO BE FILLED BY O.E.M.",
        "UNKNOWN",
    }
)
_SPACES = re.compile(r"\s+")
_SEPARATORS = re.compile(r"[\s\-]+")


def normalize_serial(raw: object) -> str:
    """Return a serial number in the form used for matching.

    Upper-case, without spaces or dashes: hand-typed serials often carry
    separators the BIOS serial Intune reports doesn't. Returns an empty string
    for blanks and placeholder serials, which never match.
    """
    if raw is None or isinstance(raw, bool):
        return ""
    text = _SPACES.sub(" ", str(raw)).strip().upper()
    if text in _JUNK_SERIALS or set(text) <= {"0", " ", "-"}:
        return ""
    return _SEPARATORS.sub("", text)


class ExemptReason(StrEnum):
    """Why an asset is not expected to be enrolled in Intune."""

    ENGINEERING = "engineering"
    OFFLINE = "offline"
    NO_OS = "no_os"
    OTHER_TOOL = "other_tool"
    OTHER = "other"

    @property
    def label(self) -> str:
        """Return the human-readable reason."""
        return _REASON_LABELS[self]


_REASON_LABELS = {
    ExemptReason.ENGINEERING: "Engineering or test equipment",
    ExemptReason.OFFLINE: "Offline or air-gapped",
    ExemptReason.NO_OS: "No operating system (peripheral, appliance)",
    ExemptReason.OTHER_TOOL: "Managed by another tool",
    ExemptReason.OTHER: "Other",
}


class MatchMethod(StrEnum):
    """How an asset was linked to an Intune device."""

    SERIAL = "serial"
    MANUAL = "manual"

    @property
    def label(self) -> str:
        """Return the human-readable method."""
        return "Serial number" if self is MatchMethod.SERIAL else "Linked by hand"


class DeviceHealth(StrEnum):
    """The health of a device that is in Intune, most urgent first."""

    NON_COMPLIANT = "non_compliant"
    STALE = "stale"
    COMPLIANT = "compliant"

    @property
    def label(self) -> str:
        """Return the human-readable state."""
        return _HEALTH_LABELS[self]


_HEALTH_LABELS = {
    DeviceHealth.NON_COMPLIANT: "Non-compliant",
    DeviceHealth.STALE: "Not seen recently",
    DeviceHealth.COMPLIANT: "Compliant",
}


def device_health(
    is_compliant: bool | None,
    last_signin_at: datetime | None,
    *,
    now: datetime,
    stale_days: int,
) -> DeviceHealth:
    """Classify a device: non-compliant beats stale, which beats compliant.

    A device that never signed in counts as stale; one whose compliance is
    unknown (``None``) is not reported as non-compliant.
    """
    if is_compliant is False:
        return DeviceHealth.NON_COMPLIANT
    if last_signin_at is None or last_signin_at < now - timedelta(days=stale_days):
        return DeviceHealth.STALE
    return DeviceHealth.COMPLIANT


_GUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)


def normalize_object_id(raw: str) -> str | None:
    """Return a lower-case Entra object ID, or None when ``raw`` isn't a GUID."""
    text = raw.strip().strip("{}").lower()
    return text if _GUID.match(text) else None


# Device details ------------------------------------------------------------
# Graph reports these as enum names; unknown values fall back to a readable
# form of the raw name, so a new Graph value never breaks a page.

ENROLLMENT_TYPES = {
    "userEnrollment": "Company Portal",
    "deviceEnrollmentManager": "Device enrollment manager",
    "appleBulkWithUser": "Apple automated enrollment",
    "appleBulkWithoutUser": "Apple automated enrollment, no user",
    "windowsAzureADJoin": "Microsoft Entra join",
    "windowsBulkUserless": "Windows bulk enrollment",
    "windowsAutoEnrollment": "Windows automatic enrollment",
    "windowsBulkAzureDomainJoin": "Windows bulk Entra join",
    "windowsCoManagement": "Co-management",
    "windowsAzureADJoinUsingDeviceAuth": "Microsoft Entra join (device auth)",
    "appleUserEnrollment": "Apple User Enrollment",
    "appleUserEnrollmentWithServiceAccount": "Apple User Enrollment",
}
OWNERSHIP = {"company": "Corporate", "personal": "Personal"}
MANAGEMENT_AGENTS = {
    "mdm": "Intune",
    "eas": "Exchange ActiveSync",
    "easMdm": "Intune and Exchange ActiveSync",
    "intuneClient": "Intune PC client",
    "easIntuneClient": "Intune PC client and Exchange ActiveSync",
    "configurationManagerClient": "Configuration Manager",
    "configurationManagerClientMdm": "Co-managed: Intune and Configuration Manager",
    "configurationManagerClientMdmEas": "Co-managed: Intune and Configuration Manager",
    "jamf": "Jamf",
    "googleCloudDevicePolicyController": "Google Cloud",
    "microsoft365ManagedMdm": "Microsoft 365",
    "msSense": "Microsoft Defender for Endpoint",
    "intuneAosp": "Intune (Android Open Source Project)",
}
JOIN_TYPES = {
    "azureADJoined": "Microsoft Entra joined",
    "azureADRegistered": "Microsoft Entra registered",
    "hybridAzureADJoined": "Microsoft Entra hybrid joined",
}
ARCHITECTURES = {"x86": "x86", "x64": "x64", "arm": "ARM", "arM64": "ARM64"}
# Threat level reported by a Mobile Threat Defense partner (e.g. Defender),
# with the chip tone it gets.
THREAT_STATES = {
    "activated": ("Activated", "grey"),
    "deactivated": ("Deactivated", "grey"),
    "secured": ("Secure", "green"),
    "lowSeverity": ("Low threat", "amber"),
    "mediumSeverity": ("Medium threat", "amber"),
    "highSeverity": ("High threat", "red"),
    "unresponsive": ("Not responding", "amber"),
    "compromised": ("Compromised", "red"),
    "misconfigured": ("Misconfigured", "amber"),
}
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_MOBILE_SYSTEMS = ("ios", "ipados", "android", "windows mobile")


def graph_label(labels: dict[str, str], value: str) -> str:
    """Return the label for a Graph enum value; empty for blank or ``unknown``."""
    if not value or value.lower() in {"unknown", "none"}:
        return ""
    if value in labels:
        return labels[value]
    words = _CAMEL.sub(" ", value).strip()
    return words[:1].upper() + words[1:].lower()


def is_mobile(operating_system: str) -> bool:
    """True for phones and tablets: they report IMEI, carrier and jailbreak."""
    return operating_system.strip().lower().startswith(_MOBILE_SYSTEMS)


def normalize_reported_mac(raw: str) -> str:
    """A MAC Intune reported, as ``AA:BB:CC:DD:EE:FF``; empty if it isn't one."""
    try:
        return normalize_mac(raw) if raw else ""
    except ValueError:
        return ""
