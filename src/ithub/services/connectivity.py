"""Intune connectivity: every active asset with its device's last check-in.

Each org lists its own Intune groups (Admin → Orgs). Devices are read live
from those groups (through a short in-memory cache) rather than stored. Staff
only: unmatched Intune devices aren't scoped the way assets are.
"""

import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from ithub.db.models import Asset, Org, OrgIntuneGroup
from ithub.domain.assets import AssetStatus
from ithub.domain.connectivity import (
    AssetRecord,
    ConnectivityMap,
    DeviceInventoryError,
    DeviceRead,
    IntuneDevice,
    MapFilter,
    Thresholds,
    build_connectivity_map,
    match_devices,
)
from ithub.domain.roles import Permission, Principal
from ithub.services.common import ServiceError, require
from ithub.timeutil import utcnow


class ConnectivityNotConfiguredError(ServiceError):
    """The Microsoft Graph connection settings are missing."""


@dataclass(frozen=True)
class DeviceSnapshot:
    """Devices read at ``fetched_at`` from ``group_ids``.

    ``failed_groups`` maps groups that couldn't be read to a message.
    ``error`` is set when the latest read failed entirely and these are the
    devices kept from the last read that worked (possibly of other groups).
    """

    devices: tuple[IntuneDevice, ...]
    fetched_at: datetime
    group_ids: frozenset[str] = frozenset()
    failed_groups: Mapping[str, str] = field(default_factory=dict)
    error: str = ""


class DeviceSource(Protocol):
    """Anything that can hand over a device snapshot for a set of groups."""

    def snapshot(
        self, group_ids: frozenset[str], *, refresh: bool = False
    ) -> DeviceSnapshot:
        """Return devices; raise DeviceInventoryError when there are none to show."""
        ...  # pragma: no cover - protocol


class CachedDeviceSource:
    """Caches a device read in memory for ``ttl``, shared by every request.

    Reads happen at most once per ``min_interval`` for the same groups, even
    when someone asks for a refresh or the last read failed, so a busy page
    can't hammer Graph. A different set of groups (an admin edited an org) is
    read straight away. After a failed read the last good devices are served
    with the error attached.
    """

    def __init__(
        self,
        fetch: Callable[[Sequence[str]], DeviceRead],
        *,
        ttl: timedelta,
        min_interval: timedelta = timedelta(minutes=1),
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._fetch = fetch
        self._ttl = ttl
        self._min_interval = min_interval
        self._clock = clock
        self._lock = threading.Lock()
        self._good: DeviceSnapshot | None = None
        self._last_attempt: tuple[datetime, frozenset[str]] | None = None
        self._last_error = ""

    def snapshot(
        self, group_ids: frozenset[str], *, refresh: bool = False
    ) -> DeviceSnapshot:
        """Return cached devices for ``group_ids``, reading them again when due."""
        with self._lock:
            now = self._clock()
            good = self._good
            fresh = (
                good is not None
                and good.group_ids == group_ids
                and now - good.fetched_at < self._ttl
            )
            may_read = (
                self._last_attempt is None
                or self._last_attempt[1] != group_ids
                or now - self._last_attempt[0] >= self._min_interval
            )
            if may_read and (refresh or not fresh):
                self._last_attempt = (now, group_ids)
                try:
                    read = self._fetch(sorted(group_ids))
                except DeviceInventoryError as exc:
                    self._last_error = str(exc)
                else:
                    self._last_error = ""
                    self._good = DeviceSnapshot(
                        tuple(read.devices),
                        now,
                        group_ids,
                        dict(read.failed_groups),
                    )
            if self._good is None:
                raise DeviceInventoryError(
                    self._last_error or "No devices have been read yet."
                )
            if self._last_error:
                return replace(self._good, error=self._last_error)
            return self._good


@dataclass(frozen=True)
class OrgChoice:
    """An org that has Intune groups, for the org filter."""

    id: int
    name: str


@dataclass(frozen=True)
class ConnectivityReport:
    """What the connectivity page shows.

    ``failed_orgs`` pairs an org name with why its devices couldn't be read;
    those orgs' assets are left out rather than shown as not in Intune.
    ``unmapped_orgs`` names orgs with active assets but no Intune groups.
    """

    map: ConnectivityMap
    thresholds: Thresholds
    fetched_at: datetime | None = None
    error: str = ""
    failed_orgs: tuple[tuple[str, str], ...] = ()
    unmapped_orgs: tuple[str, ...] = ()
    org_choices: tuple[OrgChoice, ...] = ()

    @property
    def has_groups(self) -> bool:
        """Return True when at least one org has an Intune group."""
        return bool(self.org_choices)


class ConnectivityService:
    """Joins active assets with their orgs' Intune devices, for IT staff."""

    def __init__(
        self,
        session: Session,
        principal: Principal,
        source: DeviceSource | None,
        *,
        thresholds: Thresholds,
        device_id_field: str = "",
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._session = session
        self._principal = principal
        self._source = source
        self._thresholds = thresholds
        self._device_id_field = device_id_field.strip()
        self._clock = clock

    def report(self, view: MapFilter | None = None) -> ConnectivityReport:
        """Return the map for every org that has Intune groups.

        Raises PermissionDeniedError for non-staff, ConnectivityNotConfiguredError
        when Graph isn't set up, and DeviceInventoryError when no devices can
        be read at all.
        """
        source = self._require_source()
        view = view or MapFilter()
        groups = self._group_orgs()
        assets = self._asset_records()
        mapped_orgs = {org.id for org in groups.values()}
        unmapped = sorted({a.org_name for a in assets if a.org_id not in mapped_orgs})
        choices = tuple(
            sorted(
                {OrgChoice(org.id, org.name) for org in groups.values()},
                key=lambda org: (org.name.casefold(), org.id),
            )
        )
        if not groups:
            empty = build_connectivity_map(
                match_devices([], []), self._clock(), self._thresholds, view
            )
            return ConnectivityReport(
                map=empty,
                thresholds=self._thresholds,
                unmapped_orgs=tuple(unmapped),
            )

        snapshot = source.snapshot(frozenset(groups))
        failed: dict[int, str] = {}
        for group_id, org in groups.items():
            if group_id not in snapshot.group_ids:
                failed.setdefault(org.id, snapshot.error or "Not read yet.")
            elif group_id in snapshot.failed_groups:
                failed.setdefault(org.id, snapshot.failed_groups[group_id])

        devices: dict[str, IntuneDevice] = {}
        for device in snapshot.devices:
            org = groups.get(device.group_id)
            if org is None or org.id in failed:
                continue
            key = device.device_id.casefold() or device.object_id.casefold()
            devices.setdefault(key, replace(device, org_id=org.id, org_name=org.name))
        shown_assets = [
            a for a in assets if a.org_id in mapped_orgs and a.org_id not in failed
        ]
        matches = match_devices(shown_assets, list(devices.values()))
        org_names = {org.id: org.name for org in groups.values()}
        return ConnectivityReport(
            map=build_connectivity_map(matches, self._clock(), self._thresholds, view),
            thresholds=self._thresholds,
            fetched_at=snapshot.fetched_at,
            error=snapshot.error,
            failed_orgs=tuple(
                sorted((org_names[org_id], why) for org_id, why in failed.items())
            ),
            unmapped_orgs=tuple(unmapped),
            org_choices=choices,
        )

    def refresh(self) -> None:
        """Read devices again now if the source allows; raises as ``report`` does."""
        source = self._require_source()
        groups = self._group_orgs()
        if groups:
            source.snapshot(frozenset(groups), refresh=True)

    def _require_source(self) -> DeviceSource:
        require(self._principal, Permission.ASSET_VIEW_ALL)
        if self._source is None:
            raise ConnectivityNotConfiguredError("Intune isn't connected.")
        return self._source

    def _group_orgs(self) -> dict[str, Org]:
        """Return every Intune group ID with the org it belongs to."""
        rows = self._session.execute(
            select(OrgIntuneGroup.group_id, Org).join(
                Org, Org.id == OrgIntuneGroup.org_id
            )
        )
        return {group_id: org for group_id, org in rows}

    def _asset_records(self) -> list[AssetRecord]:
        assets = self._session.scalars(
            select(Asset)
            .where(Asset.status != AssetStatus.RETIRED.value)
            .order_by(Asset.asset_tag)
        )
        return [self._record(asset) for asset in assets]

    def _record(self, asset: Asset) -> AssetRecord:
        ref = ""
        if self._device_id_field:
            value = (asset.custom_fields or {}).get(self._device_id_field)
            ref = value if isinstance(value, str) else ""
        location_org = asset.location.org
        return AssetRecord(
            id=asset.id,
            tag=asset.asset_tag,
            name=asset.name,
            location_id=asset.location_id,
            location_name=asset.location.name,
            location_org=location_org.name if location_org else None,
            device_ref=ref,
            org_id=asset.org_id,
            org_name=asset.org.name,
        )
