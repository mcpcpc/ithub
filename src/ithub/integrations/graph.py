"""Microsoft Graph: read the devices in orgs' Entra ID / Intune groups.

Signs in with the OAuth 2.0 client-credentials flow as an app registration
that has these application permissions (admin consent granted):
``GroupMember.Read.All``, ``Device.Read.All`` and
``DeviceManagementManagedDevices.Read.All``.

Device names can contain people's names, so this module logs counts and HTTP
status codes only.
"""

import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Protocol

from ithub.domain.connectivity import (
    DeviceInventoryError,
    DeviceRead,
    IntuneDevice,
    is_guid,
)

logger = logging.getLogger(__name__)

GRAPH_ROOT = "https://graph.microsoft.com/v1.0"
LOGIN_ROOT = "https://login.microsoftonline.com"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
MAX_PAGES = 200  # 200 pages of up to 999 devices; stops a runaway nextLink loop

_TENANT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")
_EXTRA_FRACTION = re.compile(r"(\.\d{6})\d+")  # Graph sends 7 fractional digits
_TOKEN_MARGIN_SECONDS = 60
_GROUP_DEVICE_FIELDS = (
    "id,deviceId,displayName,operatingSystem,approximateLastSignInDateTime"
)
_MANAGED_DEVICE_FIELDS = "azureADDeviceId,lastSyncDateTime,complianceState"


class GraphUnavailableError(DeviceInventoryError):
    """Graph could not be reached or refused; the message is safe to show staff."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class HttpTransport(Protocol):
    """Sends HTTPS requests and returns decoded JSON objects.

    Implementations raise GraphUnavailableError for HTTP errors, network
    failures and unreadable answers.
    """

    def post_form(self, url: str, data: Mapping[str, str]) -> dict[str, Any]:
        """POST ``data`` form-encoded to ``url``."""
        ...  # pragma: no cover - protocol

    def get_json(self, url: str, headers: Mapping[str, str]) -> dict[str, Any]:
        """GET ``url`` with ``headers``."""
        ...  # pragma: no cover - protocol


class UrllibTransport:
    """HttpTransport on the standard library, HTTPS only."""

    def __init__(self, timeout: float = 20.0) -> None:
        self._timeout = timeout

    def post_form(self, url: str, data: Mapping[str, str]) -> dict[str, Any]:
        """POST ``data`` form-encoded to ``url``."""
        return self._send(
            urllib.request.Request(  # noqa: S310 - scheme checked in _send
                url,
                data=urllib.parse.urlencode(data).encode(),
                method="POST",
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                },
            )
        )

    def get_json(self, url: str, headers: Mapping[str, str]) -> dict[str, Any]:
        """GET ``url`` with ``headers``."""
        return self._send(
            urllib.request.Request(  # noqa: S310 - scheme checked in _send
                url, headers={"Accept": "application/json", **headers}
            )
        )

    def _send(self, request: urllib.request.Request) -> dict[str, Any]:
        if not request.full_url.startswith("https://"):
            raise ValueError("Only HTTPS URLs are allowed.")
        try:
            with urllib.request.urlopen(  # noqa: S310 - HTTPS checked above
                request, timeout=self._timeout
            ) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise GraphUnavailableError(
                f"Microsoft answered HTTP {exc.code}.", exc.code
            ) from None
        except (OSError, TimeoutError):
            raise GraphUnavailableError("Couldn't reach Microsoft Graph.") from None
        except ValueError:
            raise GraphUnavailableError(
                "Microsoft Graph sent an answer ITHub couldn't read."
            ) from None
        if not isinstance(payload, dict):
            raise GraphUnavailableError(
                "Microsoft Graph sent an answer ITHub couldn't read."
            )
        return payload


def parse_graph_time(value: Any) -> datetime | None:
    """Return a Graph timestamp as naive UTC, or None when absent or a sentinel.

    Intune reports "never" as ``0001-01-01T00:00:00Z``.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(
            _EXTRA_FRACTION.sub(r"\1", value).replace("Z", "+00:00")
        )
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed if parsed.year >= 1980 else None


def _text(item: Mapping[str, Any], key: str) -> str:
    value = item.get(key)
    return value if isinstance(value, str) else ""


class GraphClient:
    """Reads group devices and their Intune check-in times from Graph."""

    def __init__(
        self,
        tenant_id: str,
        client_id: str,
        client_secret: str,
        *,
        transport: HttpTransport | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if not _TENANT.match(tenant_id):
            raise ValueError("The tenant ID must be a GUID or a domain name.")
        self._token_url = f"{LOGIN_ROOT}/{tenant_id}/oauth2/v2.0/token"
        self._client_id = client_id
        self._client_secret = client_secret
        self._transport = transport or UrllibTransport()
        self._monotonic = monotonic
        self._token: str | None = None
        self._token_expires = 0.0

    def read_groups(self, group_ids: Sequence[str]) -> DeviceRead:
        """Return the devices in each group, members of nested groups included.

        A device's check-in time is its Intune ``lastSyncDateTime``; devices
        Intune doesn't manage fall back to their Entra sign-in time. A group
        that can't be read is reported in ``failed_groups`` and the others are
        still returned; failing to sign in or to read Intune's device list
        fails the whole read.
        """
        for group_id in group_ids:
            if not is_guid(group_id):
                raise ValueError("A group ID must be a GUID.")
        managed = self._managed_devices() if group_ids else {}
        devices: list[IntuneDevice] = []
        failed: dict[str, str] = {}
        for group_id in group_ids:
            try:
                members = list(
                    self._items(
                        f"{GRAPH_ROOT}/groups/{group_id}/transitiveMembers/"
                        f"microsoft.graph.device?$select={_GROUP_DEVICE_FIELDS}"
                        "&$top=999"
                    )
                )
            except GraphUnavailableError as exc:
                failed[group_id] = str(exc)
                continue
            devices.extend(
                _device(
                    member,
                    managed.get(_text(member, "deviceId").casefold()),
                    group_id,
                )
                for member in members
            )
        logger.info(
            "Read %d devices from %d groups (%d failed) and %d managed devices "
            "from Microsoft Graph",
            len(devices),
            len(group_ids),
            len(failed),
            len(managed),
        )
        return DeviceRead(tuple(devices), failed)

    def _managed_devices(self) -> dict[str, Mapping[str, Any]]:
        """Return Intune's managed devices by Entra device ID, freshest sync."""
        managed: dict[str, Mapping[str, Any]] = {}
        for item in self._items(
            f"{GRAPH_ROOT}/deviceManagement/managedDevices"
            f"?$select={_MANAGED_DEVICE_FIELDS}"
        ):
            key = _text(item, "azureADDeviceId").casefold()
            if key and _later(item, managed.get(key)):
                managed[key] = item
        return managed

    def _access_token(self) -> str:
        now = self._monotonic()
        if self._token and now < self._token_expires:
            return self._token
        try:
            answer = self._transport.post_form(
                self._token_url,
                {
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "scope": GRAPH_SCOPE,
                },
            )
        except GraphUnavailableError as exc:
            if exc.status in (400, 401):
                raise GraphUnavailableError(
                    "ITHub couldn't sign in to Microsoft Graph. "
                    "Check the tenant ID, client ID and client secret.",
                    exc.status,
                ) from None
            raise
        token = answer.get("access_token")
        if not isinstance(token, str) or not token:
            raise GraphUnavailableError("Microsoft sign-in returned no access token.")
        lifetime = answer.get("expires_in", 0)
        lifetime = lifetime if isinstance(lifetime, int | float) else 0
        self._token = token
        self._token_expires = now + max(0.0, lifetime - _TOKEN_MARGIN_SECONDS)
        return token

    def _items(self, url: str) -> Iterator[Mapping[str, Any]]:
        """Yield every item of a paged collection, following ``@odata.nextLink``."""
        for _ in range(MAX_PAGES):
            page = self._get(url)
            values = page.get("value")
            if isinstance(values, list):
                yield from (item for item in values if isinstance(item, dict))
            next_link = page.get("@odata.nextLink")
            if not next_link:
                return
            # The token goes only to Graph itself, never to a host a page names.
            if not isinstance(next_link, str) or not next_link.startswith(
                GRAPH_ROOT + "/"
            ):
                raise GraphUnavailableError("Microsoft Graph sent an unexpected link.")
            url = next_link
        raise GraphUnavailableError("Microsoft Graph returned too many pages.")

    def _get(self, url: str) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self._access_token()}"}
        try:
            return self._transport.get_json(url, headers)
        except GraphUnavailableError as exc:
            if exc.status == 401:
                self._token = None
            if exc.status == 403:
                raise GraphUnavailableError(
                    "Microsoft Graph refused access (HTTP 403). The app "
                    "registration needs GroupMember.Read.All, Device.Read.All and "
                    "DeviceManagementManagedDevices.Read.All with admin consent.",
                    403,
                ) from None
            raise


def _later(item: Mapping[str, Any], current: Mapping[str, Any] | None) -> bool:
    """Return True when ``item`` synced after ``current`` (or there is no current)."""
    if current is None:
        return True
    new = parse_graph_time(item.get("lastSyncDateTime"))
    old = parse_graph_time(current.get("lastSyncDateTime"))
    return new is not None and (old is None or new > old)


def _device(
    member: Mapping[str, Any], managed: Mapping[str, Any] | None, group_id: str
) -> IntuneDevice:
    last = parse_graph_time(managed.get("lastSyncDateTime")) if managed else None
    return IntuneDevice(
        device_id=_text(member, "deviceId"),
        object_id=_text(member, "id"),
        display_name=_text(member, "displayName"),
        operating_system=_text(member, "operatingSystem"),
        last_check_in=last
        or parse_graph_time(member.get("approximateLastSignInDateTime")),
        compliance=_text(managed, "complianceState") if managed else "",
        group_id=group_id,
    )
