"""The Fleet page: how assets line up with Intune, read from the sync snapshot.

Everything here is computed from the local tables; nothing calls Graph. The
fleet of one organisation is a few thousand rows at most, so the numbers are
worked out in Python from a handful of queries rather than in SQL.

Which assets count: deployed and in-repair assets of orgs that have at least
one active Intune group. Which devices count: devices currently in an active
group of one of those orgs.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ithub.db.models import Asset, AssetDeviceLink, IntuneDevice, IntuneGroup, Org
from ithub.domain.assets import AssetStatus
from ithub.domain.intune import (
    DeviceHealth,
    ExemptReason,
    device_health,
)
from ithub.domain.roles import Permission, Principal
from ithub.services.common import Page, require
from ithub.timeutil import utcnow

COUNTED_STATUSES = (AssetStatus.DEPLOYED.value, AssetStatus.IN_REPAIR.value)


class FleetView(StrEnum):
    """The tabs of the Fleet page."""

    OVERVIEW = "overview"
    NON_COMPLIANT = "non_compliant"
    STALE = "stale"
    NOT_IN_ITHUB = "not_in_ithub"
    NOT_IN_INTUNE = "not_in_intune"
    MISMATCHED = "mismatched"
    NOT_MANAGED = "not_managed"
    ALL_DEVICES = "devices"

    @property
    def label(self) -> str:
        """Return the tab label."""
        return _VIEW_LABELS[self]


_VIEW_LABELS = {
    FleetView.OVERVIEW: "Overview",
    FleetView.NON_COMPLIANT: "Non-compliant",
    FleetView.STALE: "Not seen recently",
    FleetView.NOT_IN_ITHUB: "Not in ITHub",
    FleetView.NOT_IN_INTUNE: "Not in Intune",
    FleetView.MISMATCHED: "Mismatched",
    FleetView.NOT_MANAGED: "Not managed",
    FleetView.ALL_DEVICES: "All devices",
}


class MissingReason(StrEnum):
    """Why an asset that should be in Intune isn't counted as there."""

    LEFT_GROUPS = "left_groups"
    OTHER_ORG = "other_org"
    NOT_FOUND = "not_found"


class MismatchReason(StrEnum):
    """Why a device in an org's groups is linked to an asset that isn't counted."""

    RETIRED = "retired"
    IN_STOCK = "in_stock"
    NOT_MANAGED = "not_managed"
    OTHER_ORG = "other_org"


@dataclass
class FleetCounts:
    """The reconciliation numbers for one org, or for all of them."""

    not_managed: int = 0
    missing: int = 0
    compliant: int = 0
    stale: int = 0
    non_compliant: int = 0
    mismatched: int = 0
    not_in_ithub: int = 0

    @property
    def matched(self) -> int:
        """Assets that are in Intune, whatever their health."""
        return self.compliant + self.stale + self.non_compliant

    @property
    def assets(self) -> int:
        """Counted assets: deployed or in repair, in orgs with Intune groups."""
        return self.not_managed + self.missing + self.matched

    @property
    def expected(self) -> int:
        """Counted assets that should be in Intune (not marked not managed)."""
        return self.missing + self.matched

    @property
    def devices(self) -> int:
        """Devices currently in the org's Intune groups."""
        return self.matched + self.mismatched + self.not_in_ithub

    @property
    def coverage(self) -> float | None:
        """The share of expected assets found in Intune, or None with none expected."""
        return self.matched / self.expected if self.expected else None

    def add(self, other: FleetCounts) -> None:
        """Add another set of counts to this one."""
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(self, name) + getattr(other, name))


@dataclass(frozen=True)
class Segment:
    """One part of a segmented bar, with its position as percentages."""

    key: str
    label: str
    count: int
    start: float
    width: float


SEGMENT_ORDER = (
    ("not_managed", "Not managed"),
    ("missing", "Not in Intune"),
    ("compliant", "Compliant"),
    ("stale", "Not seen recently"),
    ("non_compliant", "Non-compliant"),
    ("mismatched", "Mismatched"),
    ("not_in_ithub", "Not in ITHub"),
)


def segments(counts: FleetCounts) -> list[Segment]:
    """Lay the counts out left to right as percentages of their total."""
    total = counts.assets + counts.mismatched + counts.not_in_ithub
    result, start = [], 0.0
    for key, label in SEGMENT_ORDER:
        value = getattr(counts, key)
        width = 100.0 * value / total if total else 0.0
        result.append(Segment(key, label, value, round(start, 3), round(width, 3)))
        start += width
    return result


@dataclass
class OrgFleet:
    """One org's row on the overview."""

    org: Org
    groups: list[IntuneGroup]
    counts: FleetCounts = field(default_factory=FleetCounts)


@dataclass(frozen=True)
class AssetRow:
    """An asset on a worklist, with its device (if any) and why it is listed."""

    asset: Asset
    device: IntuneDevice | None = None
    health: DeviceHealth | None = None
    reason: str = ""
    groups: tuple[IntuneGroup, ...] = ()


@dataclass(frozen=True)
class DeviceRow:
    """A device on a worklist, with its asset (if any) and why it is listed."""

    device: IntuneDevice
    asset: Asset | None
    groups: tuple[IntuneGroup, ...]
    health: DeviceHealth
    reason: str = ""


@dataclass
class FleetSnapshot:
    """Everything the Fleet page shows, for one scope (an org or all of them)."""

    totals: FleetCounts
    orgs: list[OrgFleet]
    orgs_without_groups: list[Org]
    lists: dict[FleetView, list[Any]]

    def count(self, view: FleetView) -> int:
        """Return how many rows a tab has."""
        return len(self.lists.get(view, []))


class FleetService:
    """Reads the Intune snapshot for the Fleet page (IT staff)."""

    def __init__(
        self,
        session: Session,
        principal: Principal,
        *,
        stale_days: int = 30,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        require(principal, Permission.ASSET_VIEW_ALL)
        self._session = session
        self._stale_days = stale_days
        self._now = now()

    def has_groups(self) -> bool:
        """Return True when at least one Intune group is set up (active or not)."""
        return self._session.scalar(select(IntuneGroup.id).limit(1)) is not None

    def health(self, device: IntuneDevice) -> DeviceHealth:
        """Classify one device."""
        return device_health(
            device.is_compliant,
            device.last_signin_at,
            now=self._now,
            stale_days=self._stale_days,
        )

    def snapshot(self, org_id: int | None = None, q: str = "") -> FleetSnapshot:
        """Compute the counts and every worklist for one org, or for all orgs."""
        groups = list(
            self._session.scalars(
                select(IntuneGroup).where(IntuneGroup.active.is_(True))
            )
        )
        groups_by_org: dict[int, list[IntuneGroup]] = {}
        for group in groups:
            groups_by_org.setdefault(group.org_id, []).append(group)
        orgs = list(
            self._session.scalars(
                select(Org).where(Org.active.is_(True)).order_by(Org.name)
            )
        )
        if org_id is not None:
            orgs = [org for org in orgs if org.id == org_id]
        per_org = {
            org.id: OrgFleet(org, sorted(groups_by_org[org.id], key=_group_key))
            for org in orgs
            if org.id in groups_by_org
        }
        without = [org for org in orgs if org.id not in groups_by_org]

        devices = list(
            self._session.scalars(
                select(IntuneDevice).where(IntuneDevice.gone_since.is_(None))
            )
        )
        device_groups = {
            device.id: tuple(
                sorted(
                    (m.group for m in device.memberships if m.group.active),
                    key=_group_key,
                )
            )
            for device in devices
        }
        links = {
            link.asset_id: link
            for link in self._session.scalars(select(AssetDeviceLink))
        }

        lists: dict[FleetView, list[Any]] = {view: [] for view in FleetView}
        self._assets(per_org, links, device_groups, lists)
        self._devices(per_org, devices, device_groups, lists)

        totals = FleetCounts()
        for row in per_org.values():
            totals.add(row.counts)
        if term := q.strip().casefold():
            for view, rows in lists.items():
                lists[view] = [row for row in rows if _matches(row, term)]
        return FleetSnapshot(
            totals=totals,
            orgs=list(per_org.values()),
            orgs_without_groups=without,
            lists=lists,
        )

    # Internals -------------------------------------------------------------

    def _assets(
        self,
        per_org: dict[int, OrgFleet],
        links: dict[int, AssetDeviceLink],
        device_groups: dict[int, tuple[IntuneGroup, ...]],
        lists: dict[FleetView, list[Any]],
    ) -> None:
        if not per_org:
            return
        assets = self._session.scalars(
            select(Asset)
            .where(
                Asset.org_id.in_(list(per_org)),
                Asset.status.in_(COUNTED_STATUSES),
            )
            .order_by(Asset.asset_tag)
        )
        for asset in assets:
            counts = per_org[asset.org_id].counts
            if not asset.intune_managed:
                counts.not_managed += 1
                lists[FleetView.NOT_MANAGED].append(AssetRow(asset))
                continue
            link = links.get(asset.id)
            device = link.device if link else None
            groups = device_groups.get(device.id, ()) if device else ()
            if device is not None and device.gone_since is None:
                if any(group.org_id == asset.org_id for group in groups):
                    health = self.health(device)
                    setattr(counts, health.value, getattr(counts, health.value) + 1)
                    row = AssetRow(asset, device, health, groups=groups)
                    if health is DeviceHealth.NON_COMPLIANT:
                        lists[FleetView.NON_COMPLIANT].append(row)
                    elif health is DeviceHealth.STALE:
                        lists[FleetView.STALE].append(row)
                    continue
                reason = MissingReason.OTHER_ORG
            elif device is not None:
                reason = MissingReason.LEFT_GROUPS
            else:
                reason = MissingReason.NOT_FOUND
            counts.missing += 1
            lists[FleetView.NOT_IN_INTUNE].append(
                AssetRow(asset, device, reason=reason.value, groups=groups)
            )
        lists[FleetView.NON_COMPLIANT].sort(
            key=lambda row: (
                row.device.non_compliant_since or self._now,
                row.asset.asset_tag,
            )
        )
        lists[FleetView.STALE].sort(
            key=lambda row: (
                row.device.last_signin_at or datetime.min,
                row.asset.asset_tag,
            )
        )

    def _devices(
        self,
        per_org: dict[int, OrgFleet],
        devices: Sequence[IntuneDevice],
        device_groups: dict[int, tuple[IntuneGroup, ...]],
        lists: dict[FleetView, list[Any]],
    ) -> None:
        for device in devices:
            groups = device_groups.get(device.id, ())
            org_ids = {group.org_id for group in groups} & set(per_org)
            if not org_ids:
                continue
            health = self.health(device)
            asset = device.link.asset if device.link else None
            reason = ""
            if asset is None:
                for org_id in org_ids:
                    per_org[org_id].counts.not_in_ithub += 1
                lists[FleetView.NOT_IN_ITHUB].append(
                    DeviceRow(device, None, groups, health)
                )
            else:
                mismatch = _mismatch(asset)
                for org_id in org_ids:
                    if mismatch is None and asset.org_id == org_id:
                        continue  # counted on the asset side
                    per_org[org_id].counts.mismatched += 1
                    reason = (mismatch or MismatchReason.OTHER_ORG).value
                if reason:
                    lists[FleetView.MISMATCHED].append(
                        DeviceRow(device, asset, groups, health, reason)
                    )
            lists[FleetView.ALL_DEVICES].append(
                DeviceRow(device, asset, groups, health, reason)
            )
        lists[FleetView.NOT_IN_ITHUB].sort(
            key=lambda row: (-row.device.first_seen_at.timestamp(), _name(row))
        )
        lists[FleetView.MISMATCHED].sort(key=_name)
        lists[FleetView.ALL_DEVICES].sort(key=_name)


def _group_key(group: IntuneGroup) -> str:
    return group.label.casefold()


def _name(row: DeviceRow) -> str:
    return (row.device.display_name or row.device.serial_number or "").casefold()


def _mismatch(asset: Asset) -> MismatchReason | None:
    """Why a linked asset isn't counted, or None when it is (in its own org)."""
    if asset.status == AssetStatus.RETIRED.value:
        return MismatchReason.RETIRED
    if asset.status == AssetStatus.IN_STOCK.value:
        return MismatchReason.IN_STOCK
    if not asset.intune_managed:
        return MismatchReason.NOT_MANAGED
    return None


def _matches(row: AssetRow | DeviceRow, term: str) -> bool:
    asset, device = row.asset, row.device
    values = []
    if asset is not None:
        values += [asset.asset_tag, asset.name]
        values += [str(v) for v in (asset.custom_fields or {}).values()]
    if device is not None:
        values += [device.display_name, device.serial_number, device.primary_user]
    return any(term in value.casefold() for value in values if value)


def paginate_rows(rows: Sequence[Any], page: int, per_page: int) -> Page[Any]:
    """Return one page of an in-memory list, clamping ``page`` into range."""
    pages = max(1, -(-len(rows) // per_page))
    page = min(max(1, page), pages)
    start = (page - 1) * per_page
    return Page(
        items=list(rows[start : start + per_page]),
        total=len(rows),
        page=page,
        per_page=per_page,
    )


EXEMPT_REASON_CHOICES = [(reason.value, reason.label) for reason in ExemptReason]
