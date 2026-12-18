"""A small, read-only Microsoft Graph client for Intune device groups.

Uses the client-credentials flow (an app registration with application
permissions ``GroupMember.Read.All``, ``Device.Read.All`` and
``DeviceManagementManagedDevices.Read.All``, plus the optional
``User.ReadBasic.All`` to name the users who signed in to a device) and the
standard library only.

Every request is counted, ``$batch`` sub-requests individually, because Graph
throttles per request; ``429``/``503`` answers are retried after the
``Retry-After`` the service asks for. The client secret and access token are
never logged or put into an exception message.
"""

from __future__ import annotations

import json
import re
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from os import PathLike
from typing import Any, Protocol
from urllib.parse import quote, urlencode

from ithub.domain.intune import normalize_object_id

GRAPH_ROOT = "https://graph.microsoft.com/v1.0"
BETA_ROOT = "https://graph.microsoft.com/beta"
LOGIN_ROOT = "https://login.microsoftonline.com"
SCOPE = "https://graph.microsoft.com/.default"
PAGE_SIZE = 999
BATCH_SIZE = 20
RETRY_STATUSES = frozenset({429, 503, 504})

_DEVICE_FIELDS = (
    "id",
    "deviceId",
    "displayName",
    "accountEnabled",
    "isCompliant",
    "isManaged",
    "approximateLastSignInDateTime",
    "operatingSystem",
    "operatingSystemVersion",
    "manufacturer",
    "model",
)
_MANAGED_FIELDS = (
    "id",
    "azureADDeviceId",
    "serialNumber",
    "complianceState",
    "lastSyncDateTime",
    "userPrincipalName",
    "userId",
    "userDisplayName",
    "emailAddress",
    "wiFiMacAddress",
    "ethernetMacAddress",
    "imei",
    "meid",
    "phoneNumber",
    "subscriberCarrier",
    "totalStorageSpaceInBytes",
    "freeStorageSpaceInBytes",
    "isEncrypted",
    "isSupervised",
    "jailBroken",
    "partnerReportedThreatState",
    "managementCertificateExpirationDate",
    "complianceGracePeriodExpirationDateTime",
    "enrolledDateTime",
    "deviceEnrollmentType",
    "managedDeviceOwnerType",
    "managementAgent",
    "deviceCategoryDisplayName",
)
# Only on the beta endpoint, and ``hardwareInformation`` only on a single-device
# GET: fetched when someone opens a device's page, never by the sync.
_BETA_FIELDS = (
    "id",
    "hardwareInformation",
    "physicalMemoryInBytes",
    "processorArchitecture",
    "joinType",
    "autopilotEnrolled",
    "usersLoggedOn",
)


# Results -------------------------------------------------------------------


@dataclass(frozen=True)
class GroupInfo:
    """An Entra group's name and how many devices it contains (nested included)."""

    object_id: str
    display_name: str
    device_count: int | None


@dataclass(frozen=True)
class EntraDevice:
    """The Entra ID properties of one device in a group."""

    object_id: str
    device_id: str
    display_name: str = ""
    account_enabled: bool = True
    is_compliant: bool | None = None
    is_managed: bool | None = None
    last_signin_at: datetime | None = None
    operating_system: str = ""
    os_version: str = ""
    manufacturer: str = ""
    model: str = ""


@dataclass(frozen=True)
class ManagedDevice:
    """The Intune record of a device: what Entra doesn't know (serial, check-in)."""

    managed_device_id: str
    entra_device_id: str
    serial_number: str = ""
    compliance_state: str = ""
    last_checkin_at: datetime | None = None
    primary_user: str = ""
    primary_user_id: str = ""
    primary_user_name: str = ""
    primary_user_email: str = ""
    wifi_mac: str = ""
    ethernet_mac: str = ""
    imei: str = ""
    meid: str = ""
    phone_number: str = ""
    carrier: str = ""
    storage_total_bytes: int | None = None
    storage_free_bytes: int | None = None
    is_encrypted: bool | None = None
    is_supervised: bool | None = None
    jailbroken: str = ""
    threat_state: str = ""
    cert_expires_at: datetime | None = None
    grace_period_ends_at: datetime | None = None
    enrolled_at: datetime | None = None
    enrollment_type: str = ""
    ownership: str = ""
    management_agent: str = ""
    category: str = ""


@dataclass(frozen=True)
class SignIn:
    """A user who signed in to a device, and when they last did."""

    user_id: str
    last_signin_at: datetime | None = None


@dataclass(frozen=True)
class DeviceHardware:
    """Beta-only Intune details of one device, read when its page is opened."""

    memory_bytes: int | None = None
    processor_architecture: str = ""
    join_type: str = ""
    autopilot_enrolled: bool | None = None
    ip_address: str = ""
    subnet: str = ""
    wired_ip_addresses: tuple[str, ...] = ()
    bios_version: str = ""
    tpm_version: str = ""
    tpm_manufacturer: str = ""
    os_edition: str = ""
    os_build: str = ""
    battery_health_percent: int | None = None
    sign_ins: tuple[SignIn, ...] = ()


@dataclass(frozen=True)
class UserInfo:
    """The name of an Entra user."""

    user_id: str
    display_name: str = ""
    user_principal_name: str = ""


class GraphError(Exception):
    """Graph refused or failed a request; the message is safe to show admins."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class GraphAuthError(GraphError):
    """The credentials were rejected or a permission is missing."""


class GraphNotFoundError(GraphError):
    """The group (or other object) does not exist in this tenant."""


class GraphClient(Protocol):
    """What the sync needs from Graph; tests substitute a fake."""

    requests: int
    waits: int

    def group(self, object_id: str) -> GroupInfo:
        """Return a group's name and device count."""

    def group_devices(self, object_id: str) -> list[EntraDevice]:
        """Return every device in a group, including nested groups."""

    def managed_devices(
        self, entra_device_ids: Sequence[str]
    ) -> dict[str, ManagedDevice]:
        """Return Intune records keyed by Entra device ID; unknown IDs are absent."""

    def device_hardware(self, managed_device_id: str) -> DeviceHardware:
        """Return one device's beta-only Intune details."""

    def users(self, user_ids: Sequence[str]) -> dict[str, UserInfo]:
        """Return user names keyed by ID; users Graph won't show are absent."""


# Transport -----------------------------------------------------------------


@dataclass(frozen=True)
class HttpRequest:
    """One outgoing HTTP request."""

    method: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes | None = None


@dataclass(frozen=True)
class HttpResponse:
    """One HTTP response; header names are lower-case."""

    status: int
    headers: dict[str, str]
    body: bytes


Transport = Callable[[HttpRequest], HttpResponse]


def tls_context(ca_file: str | PathLike[str] | None = None) -> ssl.SSLContext:
    """Return a verifying TLS context: the system's CAs, plus ``ca_file`` if given.

    ``ca_file`` (PEM, one or more certificates) is *added* to the system trust
    store, for networks whose proxy inspects HTTPS and re-signs it with its own
    root CA. Verification itself is never turned off.
    """
    context = ssl.create_default_context()
    if ca_file is not None:
        try:
            context.load_verify_locations(cafile=ca_file)
        except (OSError, ssl.SSLError) as exc:
            raise ValueError(
                f"ITHUB_CA_FILE ({ca_file}) isn't a readable PEM certificate file: "
                f"{exc}"
            ) from None
    return context


def urllib_transport(
    request: HttpRequest,
    timeout: float = 30.0,
    *,
    context: ssl.SSLContext | None = None,
) -> HttpResponse:
    """Send ``request`` with urllib; HTTP error statuses are returned, not raised.

    ``context`` defaults to Python's verifying default; see :func:`tls_context`.
    """
    if not request.url.startswith(("https://graph.microsoft.com/", LOGIN_ROOT)):
        raise GraphError("Refusing to call a host other than Microsoft Graph.")
    outgoing = urllib.request.Request(  # noqa: S310 - https Graph/login URLs only
        request.url, data=request.body, headers=request.headers, method=request.method
    )
    try:
        opened = urllib.request.urlopen(  # noqa: S310
            outgoing, timeout=timeout, context=context
        )
        with opened as response:
            headers = {k.lower(): v for k, v in response.headers.items()}
            return HttpResponse(response.status, headers, response.read())
    except urllib.error.HTTPError as exc:
        headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
        return HttpResponse(exc.code, headers, exc.read() or b"")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise GraphError(
                f"Couldn't verify Microsoft Graph's certificate: {reason}. If a "
                "proxy inspects HTTPS on this network, set ITHUB_CA_FILE to its "
                "root CA certificate."
            ) from None
        raise GraphError(f"Couldn't reach Microsoft Graph: {reason}.") from None


# Parsing -------------------------------------------------------------------

_FRACTION = re.compile(r"\.(\d+)")


def parse_graph_datetime(value: Any) -> datetime | None:
    """Parse a Graph timestamp into naive UTC; placeholders (year 1) become None."""
    if not isinstance(value, str) or not value:
        return None
    text = _FRACTION.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), value)
    text = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed if parsed.year >= 1971 else None


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _count(value: Any) -> int | None:
    """A non-negative whole number; Graph sends Int64 as a number or a string."""
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def entra_device_from(item: dict[str, Any]) -> EntraDevice:
    """Build an EntraDevice from a Graph ``device`` object."""
    return EntraDevice(
        object_id=_text(item.get("id")).lower(),
        device_id=_text(item.get("deviceId")).lower(),
        display_name=_text(item.get("displayName")),
        account_enabled=item.get("accountEnabled") is not False,
        is_compliant=_flag(item.get("isCompliant")),
        is_managed=_flag(item.get("isManaged")),
        last_signin_at=parse_graph_datetime(item.get("approximateLastSignInDateTime")),
        operating_system=_text(item.get("operatingSystem")),
        os_version=_text(item.get("operatingSystemVersion")),
        manufacturer=_text(item.get("manufacturer")),
        model=_text(item.get("model")),
    )


def managed_device_from(item: dict[str, Any]) -> ManagedDevice:
    """Build a ManagedDevice from a Graph ``managedDevice`` object."""
    return ManagedDevice(
        managed_device_id=_text(item.get("id")).lower(),
        entra_device_id=_text(item.get("azureADDeviceId")).lower(),
        serial_number=_text(item.get("serialNumber")),
        compliance_state=_text(item.get("complianceState")),
        last_checkin_at=parse_graph_datetime(item.get("lastSyncDateTime")),
        primary_user=_text(item.get("userPrincipalName")),
        primary_user_id=(normalize_object_id(_text(item.get("userId"))) or ""),
        primary_user_name=_text(item.get("userDisplayName")),
        primary_user_email=_text(item.get("emailAddress")),
        wifi_mac=_text(item.get("wiFiMacAddress")),
        ethernet_mac=_text(item.get("ethernetMacAddress")),
        imei=_text(item.get("imei")),
        meid=_text(item.get("meid")),
        phone_number=_text(item.get("phoneNumber")),
        carrier=_text(item.get("subscriberCarrier")),
        storage_total_bytes=_count(item.get("totalStorageSpaceInBytes")) or None,
        storage_free_bytes=_count(item.get("freeStorageSpaceInBytes")),
        is_encrypted=_flag(item.get("isEncrypted")),
        is_supervised=_flag(item.get("isSupervised")),
        jailbroken=_text(item.get("jailBroken")),
        threat_state=_text(item.get("partnerReportedThreatState")),
        cert_expires_at=parse_graph_datetime(
            item.get("managementCertificateExpirationDate")
        ),
        grace_period_ends_at=parse_graph_datetime(
            item.get("complianceGracePeriodExpirationDateTime")
        ),
        enrolled_at=parse_graph_datetime(item.get("enrolledDateTime")),
        enrollment_type=_text(item.get("deviceEnrollmentType")),
        ownership=_text(item.get("managedDeviceOwnerType")),
        management_agent=_text(item.get("managementAgent")),
        category=_text(item.get("deviceCategoryDisplayName")),
    )


def device_hardware_from(item: dict[str, Any]) -> DeviceHardware:
    """Build DeviceHardware from a beta ``managedDevice`` object."""
    hardware = item.get("hardwareInformation")
    if not isinstance(hardware, dict):
        hardware = {}
    wired = hardware.get("wiredIPv4Addresses")
    sign_ins = []
    for entry in item.get("usersLoggedOn") or []:
        if not isinstance(entry, dict):
            continue
        user_id = normalize_object_id(_text(entry.get("userId")))
        if user_id:
            sign_ins.append(
                SignIn(user_id, parse_graph_datetime(entry.get("lastLogOnDateTime")))
            )
    sign_ins.sort(key=lambda s: s.last_signin_at or datetime.min, reverse=True)
    battery = _count(hardware.get("batteryHealthPercentage"))
    return DeviceHardware(
        # Graph reports 0 when it doesn't know the memory size.
        memory_bytes=_count(item.get("physicalMemoryInBytes")) or None,
        processor_architecture=_text(item.get("processorArchitecture")),
        join_type=_text(item.get("joinType")),
        autopilot_enrolled=_flag(item.get("autopilotEnrolled")),
        ip_address=_text(hardware.get("ipAddressV4")),
        subnet=_text(hardware.get("subnetAddress")),
        wired_ip_addresses=(
            tuple(text for text in (_text(v) for v in wired or []) if text)
            if isinstance(wired, list)
            else ()
        ),
        bios_version=_text(hardware.get("systemManagementBIOSVersion")),
        tpm_version=_text(hardware.get("tpmVersion")),
        tpm_manufacturer=_text(hardware.get("tpmManufacturer")),
        os_edition=_text(hardware.get("operatingSystemEdition")),
        os_build=_text(hardware.get("osBuildNumber")),
        battery_health_percent=battery if battery and battery <= 100 else None,
        sign_ins=tuple(sign_ins),
    )


def _json(body: bytes) -> Any:
    try:
        return json.loads(body.decode("utf-8")) if body else {}
    except (UnicodeDecodeError, ValueError):
        return {}


def _graph_message(payload: Any) -> str:
    """Pull Graph's own error message out of an error body, if it has one."""
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"].strip()[:300]
    return ""


def _retry_after(headers: dict[str, str], attempt: int) -> float:
    try:
        return max(1.0, float(headers.get("retry-after", "")))
    except ValueError:
        return float(2 ** (attempt + 1))


# Client --------------------------------------------------------------------


class HttpGraphClient:
    """Graph client for one tenant and app registration."""

    def __init__(
        self,
        tenant_id: str,
        client_id: str,
        client_secret: str,
        *,
        transport: Transport = urllib_transport,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        max_retries: int = 4,
        max_wait: float = 120.0,
    ) -> None:
        self._tenant_id = tenant_id.strip()
        self._client_id = client_id.strip()
        self._client_secret = client_secret
        self._transport = transport
        self._sleep = sleep
        self._clock = clock
        self._max_retries = max_retries
        self._max_wait = max_wait
        self._token: str | None = None
        self._token_expires = 0.0
        self.requests = 0
        self.waits = 0

    # Public API ------------------------------------------------------------

    def group(self, object_id: str) -> GroupInfo:
        """Return a group's display name and transitive device count (2 requests).

        The count is a nicety for the setup page: if Graph won't give it, the
        group is still returned, with ``device_count`` None.
        """
        group_id = self._guid(object_id)
        payload = self._get(f"/groups/{group_id}?$select=id,displayName")
        name = _text(payload.get("displayName"))
        try:
            # $count answers in plain text; asking for JSON gets a 415.
            count_body = self._request(
                "GET",
                f"{GRAPH_ROOT}/groups/{group_id}/transitiveMembers"
                "/microsoft.graph.device/$count",
                headers={"Accept": "text/plain", "ConsistencyLevel": "eventual"},
            ).body
            count: int | None = int(count_body.decode("utf-8-sig").strip())
        except GraphAuthError:
            raise
        except (GraphError, UnicodeDecodeError, ValueError):
            count = None
        return GroupInfo(group_id, name, count)

    def group_devices(self, object_id: str) -> list[EntraDevice]:
        """Return every device in the group, nested groups included."""
        group_id = self._guid(object_id)
        query = urlencode(
            {"$select": ",".join(_DEVICE_FIELDS), "$top": PAGE_SIZE}, quote_via=quote
        )
        url = (
            f"{GRAPH_ROOT}/groups/{group_id}/transitiveMembers/microsoft.graph.device"
            f"?{query}"
        )
        devices = []
        for item in self._pages(url):
            device = entra_device_from(item)
            if device.object_id and device.device_id:
                devices.append(device)
        return devices

    def managed_devices(
        self, entra_device_ids: Sequence[str]
    ) -> dict[str, ManagedDevice]:
        """Look up Intune records, 20 per ``$batch`` request."""
        ids = []
        for raw in entra_device_ids:
            normalized = normalize_object_id(raw)
            if normalized and normalized not in ids:
                ids.append(normalized)
        found: dict[str, ManagedDevice] = {}
        for start in range(0, len(ids), BATCH_SIZE):
            found.update(self._batch_lookup(ids[start : start + BATCH_SIZE]))
        return found

    def device_hardware(self, managed_device_id: str) -> DeviceHardware:
        """Read one device's beta-only details (1 request).

        ``hardwareInformation`` is left out of list and filter queries, so this
        is one request per device: callers fetch it for a single device on
        demand, never for the whole fleet.
        """
        device_id = self._guid(managed_device_id)
        query = urlencode({"$select": ",".join(_BETA_FIELDS)}, quote_via=quote)
        url = f"{BETA_ROOT}/deviceManagement/managedDevices/{device_id}?{query}"
        payload = _json(self._request("GET", url).body)
        return device_hardware_from(payload if isinstance(payload, dict) else {})

    def users(self, user_ids: Sequence[str]) -> dict[str, UserInfo]:
        """Look up user names, 20 per ``$batch`` request.

        Reading users needs ``User.ReadBasic.All``, which the app may not have:
        users Graph refuses or can't find are left out rather than raising.
        """
        ids = []
        for raw in user_ids:
            normalized = normalize_object_id(raw)
            if normalized and normalized not in ids:
                ids.append(normalized)
        found: dict[str, UserInfo] = {}
        for start in range(0, len(ids), BATCH_SIZE):
            chunk = ids[start : start + BATCH_SIZE]
            body = {
                "requests": [
                    {
                        "id": str(index),
                        "method": "GET",
                        "url": f"/users/{user_id}"
                        "?$select=id,displayName,userPrincipalName",
                    }
                    for index, user_id in enumerate(chunk, start=1)
                ]
            }
            payload = self._post_json("/$batch", body, count=len(chunk))
            for response in payload.get("responses", []):
                if response.get("status") != 200:
                    continue
                item = response.get("body") or {}
                user_id = normalize_object_id(_text(item.get("id")))
                if user_id in chunk:
                    found[user_id] = UserInfo(
                        user_id,
                        _text(item.get("displayName")),
                        _text(item.get("userPrincipalName")),
                    )
        return found

    # Internals -------------------------------------------------------------

    @staticmethod
    def _guid(object_id: str) -> str:
        guid = normalize_object_id(object_id)
        if guid is None:
            raise GraphError("That isn't a valid object ID.")
        return guid

    def _batch_lookup(self, ids: list[str]) -> dict[str, ManagedDevice]:
        select = ",".join(_MANAGED_FIELDS)
        pending = {
            str(index): device_id for index, device_id in enumerate(ids, start=1)
        }
        found: dict[str, ManagedDevice] = {}
        attempt = 0
        while pending:
            body = {
                "requests": [
                    {
                        "id": request_id,
                        "method": "GET",
                        "url": "/deviceManagement/managedDevices?"
                        + urlencode(
                            {
                                "$filter": f"azureADDeviceId eq '{device_id}'",
                                "$select": select,
                            },
                            quote_via=quote,
                        ),
                    }
                    for request_id, device_id in pending.items()
                ]
            }
            payload = self._post_json("/$batch", body, count=len(pending))
            retry: dict[str, str] = {}
            wait = 0.0
            for response in payload.get("responses", []):
                request_id = str(response.get("id"))
                if request_id not in pending:
                    continue
                status = response.get("status")
                if status in RETRY_STATUSES:
                    retry[request_id] = pending[request_id]
                    headers = {
                        str(k).lower(): str(v)
                        for k, v in (response.get("headers") or {}).items()
                    }
                    wait = max(wait, _retry_after(headers, attempt))
                elif status in (401, 403):
                    raise GraphAuthError(
                        "Graph refused the Intune device lookup. Check that the "
                        "app has DeviceManagementManagedDevices.Read.All.",
                        status,
                    )
                elif status == 400:
                    # A malformed lookup fails for every device alike; skipping
                    # it would silently stop serial numbers being read.
                    message = _graph_message(response.get("body"))
                    raise GraphError(
                        "Graph rejected the Intune device lookup"
                        + (f": {message}" if message else "."),
                        status,
                    )
                elif status == 200:
                    values = (response.get("body") or {}).get("value") or []
                    if values:
                        record = managed_device_from(values[0])
                        found[record.entra_device_id or pending[request_id]] = record
            if retry:
                attempt += 1
                if attempt > self._max_retries:
                    raise GraphError(
                        "Graph kept throttling the Intune device lookup.", 429
                    )
                self._wait(wait)
            pending = retry
        return found

    def _pages(self, url: str) -> Iterator[dict[str, Any]]:
        next_url: str | None = url
        while next_url:
            if not next_url.startswith(GRAPH_ROOT + "/"):
                raise GraphError("Graph returned an unexpected paging link.")
            response = self._request(
                "GET", next_url, headers={"ConsistencyLevel": "eventual"}
            )
            payload = _json(response.body)
            yield from (
                item for item in payload.get("value", []) if isinstance(item, dict)
            )
            link = payload.get("@odata.nextLink")
            next_url = link if isinstance(link, str) else None

    def _get(self, path: str) -> dict[str, Any]:
        payload = _json(self._request("GET", GRAPH_ROOT + path).body)
        return payload if isinstance(payload, dict) else {}

    def _post_json(self, path: str, body: Any, *, count: int) -> dict[str, Any]:
        response = self._request(
            "POST",
            GRAPH_ROOT + path,
            body=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            count=count,
        )
        payload = _json(response.body)
        return payload if isinstance(payload, dict) else {}

    def _request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        count: int = 1,
    ) -> HttpResponse:
        attempt = 0
        while True:
            all_headers = {
                "Authorization": f"Bearer {self._access_token()}",
                "Accept": "application/json",
                **(headers or {}),
            }
            response = self._transport(HttpRequest(method, url, all_headers, body))
            self.requests += count
            if response.status in RETRY_STATUSES and attempt < self._max_retries:
                self._wait(_retry_after(response.headers, attempt))
                attempt += 1
                continue
            if response.status == 401:
                self._token = None
                raise GraphAuthError(
                    "Graph rejected the app's credentials (401). The client "
                    "secret may have expired or been revoked.",
                    401,
                )
            if response.status == 403:
                raise GraphAuthError(
                    "Graph refused the request (403): the app is missing a "
                    "permission or admin consent. "
                    + _graph_message(_json(response.body)),
                    403,
                )
            if response.status == 404:
                raise GraphNotFoundError(
                    "Graph couldn't find that object in this tenant.", 404
                )
            if response.status in RETRY_STATUSES:
                raise GraphError("Graph kept throttling requests. Try later.", 429)
            if response.status >= 400:
                message = _graph_message(_json(response.body))
                raise GraphError(
                    f"Graph answered {response.status}"
                    + (f": {message}" if message else "."),
                    response.status,
                )
            return response

    def _wait(self, seconds: float) -> None:
        self.waits += 1
        self._sleep(min(seconds, self._max_wait))

    def _access_token(self) -> str:
        if self._token and self._clock() < self._token_expires:
            return self._token
        form = urlencode(
            {
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "scope": SCOPE,
                "grant_type": "client_credentials",
            }
        ).encode("ascii")
        tenant = quote(self._tenant_id, safe="")
        response = self._transport(
            HttpRequest(
                "POST",
                f"{LOGIN_ROOT}/{tenant}/oauth2/v2.0/token",
                {"Content-Type": "application/x-www-form-urlencoded"},
                form,
            )
        )
        payload = _json(response.body)
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if response.status != 200 or not isinstance(token, str):
            code = ""
            if isinstance(payload, dict):
                codes = payload.get("error_codes")
                if isinstance(codes, list) and codes:
                    code = f" (AADSTS{codes[0]})"
            raise GraphAuthError(
                "Microsoft Entra ID refused to issue a token"
                f"{code}. Check the tenant ID, client ID and client secret.",
                response.status,
            )
        try:
            lifetime = float(payload.get("expires_in", 3600))
        except (TypeError, ValueError):
            lifetime = 3600.0
        self._token = token
        self._token_expires = self._clock() + max(60.0, lifetime - 300.0)
        return token
