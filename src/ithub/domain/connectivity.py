"""Intune check-in freshness for assets (pure: no I/O).

"Connectivity" here means how recently a device last checked in with Intune
(or, failing that, signed in to Entra ID). It is a freshness signal, not a
live reachability test: a device that checked in an hour ago may be off now.

Each org has its own Intune groups, and no group is shared between orgs, so
every device belongs to exactly one org. Assets are matched to devices by an
explicit device ID stored on the asset, or else by asset tag equal to the
device's display name, preferring the asset's own org. A match in another org
is kept but flagged, because the asset record or the group membership is
probably out of date.
"""

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

MAX_GROUPS_PER_ORG = 20
_GUID = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
_SEPARATORS = re.compile(r"[\s,;]+")


def is_guid(value: str) -> bool:
    """Return True when ``value`` is a directory object ID (any letter case)."""
    return bool(_GUID.match(value.lower()))


def parse_group_ids(raw: str) -> tuple[list[str], str | None]:
    """Split pasted group IDs into unique lower-case GUIDs, in the order given.

    IDs may be separated by new lines, spaces, commas or semicolons. Returns
    the IDs and an error message, or None when every ID is valid.
    """
    ids: list[str] = []
    for part in _SEPARATORS.split(raw.strip()):
        if not part:
            continue
        if not is_guid(part):
            return [], f"“{part[:40]}” isn't a group object ID (a GUID)."
        if part.lower() not in ids:
            ids.append(part.lower())
    if len(ids) > MAX_GROUPS_PER_ORG:
        return [], f"Use at most {MAX_GROUPS_PER_ORG} groups per org."
    return ids, None


class DeviceInventoryError(Exception):
    """The device inventory couldn't be read; the message is safe to show staff."""


class ConnectivityState(StrEnum):
    """How recently an asset's device checked in, worst first in ``SEVERITY``."""

    CHECKED_IN = "checked_in"
    STALE = "stale"
    NOT_SEEN = "not_seen"
    NOT_IN_INTUNE = "not_in_intune"

    @property
    def label(self) -> str:
        """Return the human-readable state."""
        return _LABELS[self]


_LABELS = {
    ConnectivityState.CHECKED_IN: "Checked in",
    ConnectivityState.STALE: "Stale",
    ConnectivityState.NOT_SEEN: "Not seen",
    ConnectivityState.NOT_IN_INTUNE: "Not in Intune",
}

# Display and sort order: the states that need a technician come first.
SEVERITY = (
    ConnectivityState.NOT_SEEN,
    ConnectivityState.STALE,
    ConnectivityState.NOT_IN_INTUNE,
    ConnectivityState.CHECKED_IN,
)
_RANK = {state: rank for rank, state in enumerate(SEVERITY)}


@dataclass(frozen=True)
class Thresholds:
    """Ages that separate checked in, stale and not seen."""

    fresh: timedelta = timedelta(hours=24)
    stale: timedelta = timedelta(days=7)

    def __post_init__(self) -> None:
        if not timedelta(0) < self.fresh < self.stale:
            raise ValueError("Need 0 < fresh < stale.")


@dataclass(frozen=True)
class IntuneDevice:
    """A device in one of an org's Intune groups, as far as ITHub needs it.

    ``device_id`` is the Entra device ID and ``object_id`` the directory object
    ID; either may be stored on an asset to link it explicitly. ``group_id``
    is the group the device was read from and ``org_id`` / ``org_name`` the
    org that group belongs to. ``display_name`` may contain a person's name:
    never log it.
    """

    device_id: str
    display_name: str
    object_id: str = ""
    operating_system: str = ""
    last_check_in: datetime | None = None
    compliance: str = ""
    group_id: str = ""
    org_id: int | None = None
    org_name: str = ""


@dataclass(frozen=True)
class DeviceRead:
    """One read of the inventory: devices, plus groups that couldn't be read.

    ``failed_groups`` maps a group ID to a message that is safe to show staff.
    """

    devices: tuple[IntuneDevice, ...] = ()
    failed_groups: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AssetRecord:
    """The parts of an asset the connectivity map shows.

    ``device_ref`` is the asset's explicit Intune device ID, if it has one.
    """

    id: int
    tag: str
    name: str
    location_id: int
    location_name: str
    location_org: str | None = None
    device_ref: str = ""
    org_id: int = 0
    org_name: str = ""


@dataclass(frozen=True)
class AssetConnectivity:
    """One asset, its matched device (if any) and its state."""

    asset: AssetRecord
    device: IntuneDevice | None
    state: ConnectivityState

    @property
    def wrong_org(self) -> bool:
        """Return True when the device is in another org's Intune group."""
        return (
            self.device is not None
            and self.device.org_id is not None
            and self.device.org_id != self.asset.org_id
        )

    @property
    def needs_attention(self) -> bool:
        """Return True unless the asset checked in recently from its own org."""
        return self.state != ConnectivityState.CHECKED_IN or self.wrong_org


@dataclass(frozen=True)
class MatchResult:
    """Every asset with its device or None, plus devices no asset claimed."""

    pairs: tuple[tuple[AssetRecord, IntuneDevice | None], ...]
    unmatched_devices: tuple[IntuneDevice, ...]


@dataclass(frozen=True)
class LocationGroup:
    """One org's assets at one location; counts cover all of them, unfiltered."""

    location_id: int
    location_name: str
    location_org: str | None
    items: tuple[AssetConnectivity, ...]
    counts: Mapping[ConnectivityState, int]
    wrong_org: int = 0

    @property
    def total(self) -> int:
        """Return the number of assets at this location."""
        return sum(self.counts.values())

    @property
    def needs_attention(self) -> bool:
        """Return True when any asset here needs a technician."""
        checked_in = self.counts.get(ConnectivityState.CHECKED_IN, 0)
        return checked_in < self.total or self.wrong_org > 0


@dataclass(frozen=True)
class OrgSection:
    """One org: its locations worst first and the devices no asset claimed."""

    org_id: int
    org_name: str
    locations: tuple[LocationGroup, ...]
    unmatched_devices: tuple[IntuneDevice, ...] = ()


@dataclass(frozen=True)
class MapFilter:
    """What the map lists: one state, wrong-org matches only, and/or one org."""

    state: ConnectivityState | None = None
    wrong_org_only: bool = False
    org_id: int | None = None

    def shows(self, item: AssetConnectivity) -> bool:
        """Return True when ``item`` passes the state and wrong-org filters."""
        if self.wrong_org_only and not item.wrong_org:
            return False
        return self.state in (None, item.state)

    @property
    def narrowed(self) -> bool:
        """Return True when a state or wrong-org filter is on."""
        return self.state is not None or self.wrong_org_only


@dataclass(frozen=True)
class ConnectivityMap:
    """Orgs by name, with totals for every state (within the org filter)."""

    orgs: tuple[OrgSection, ...]
    totals: Mapping[ConnectivityState, int]
    wrong_org: int = 0
    total_assets: int = 0
    filter: MapFilter = field(default_factory=MapFilter)

    @property
    def unmatched_count(self) -> int:
        """Return how many devices no asset claimed, across the shown orgs."""
        return sum(len(org.unmatched_devices) for org in self.orgs)


def classify(
    last_check_in: datetime | None, now: datetime, thresholds: Thresholds
) -> ConnectivityState:
    """Return the state of a device that last checked in at ``last_check_in``."""
    if last_check_in is None:
        return ConnectivityState.NOT_SEEN
    age = now - last_check_in
    if age <= thresholds.fresh:
        return ConnectivityState.CHECKED_IN
    if age <= thresholds.stale:
        return ConnectivityState.STALE
    return ConnectivityState.NOT_SEEN


def _freshest(devices: Iterable[IntuneDevice]) -> IntuneDevice | None:
    """Return the device that checked in last (re-enrolment leaves duplicates)."""
    return max(
        devices,
        key=lambda d: (d.last_check_in is not None, d.last_check_in or datetime.min),
        default=None,
    )


def match_devices(
    assets: Sequence[AssetRecord], devices: Sequence[IntuneDevice]
) -> MatchResult:
    """Pair each asset with at most one device; each device goes to one asset.

    An asset with a ``device_ref`` matches only the device with that Entra
    device ID or object ID, whichever org's group holds it, so a deliberate
    link is never second-guessed. Other assets match a device whose display
    name equals the tag, ignoring case: a device in the asset's own org first,
    then one in any other org (shown as a wrong-org match). When several
    devices qualify, the freshest wins and the rest stay unmatched.
    """
    by_ref: dict[str, list[IntuneDevice]] = {}
    by_name: dict[str, list[IntuneDevice]] = {}
    for device in devices:
        for ref in {device.device_id.casefold(), device.object_id.casefold()} - {""}:
            by_ref.setdefault(ref, []).append(device)
        if device.display_name:
            by_name.setdefault(device.display_name.casefold(), []).append(device)

    claimed: set[int] = set()
    chosen: dict[int, IntuneDevice] = {}

    def claim(asset: AssetRecord, candidates: list[IntuneDevice]) -> None:
        free = [d for d in candidates if id(d) not in claimed]
        own = [d for d in free if d.org_id in (None, asset.org_id)]
        device = _freshest(own) or _freshest(free)
        if device is not None:
            claimed.add(id(device))
            chosen[asset.id] = device

    # Explicit links first, so a tag match can't take a device that is linked.
    for asset in assets:
        if asset.device_ref.strip():
            claim(asset, by_ref.get(asset.device_ref.strip().casefold(), []))
    # Then tags: every asset's own org before any cross-org match.
    for own_org_only in (True, False):
        for asset in assets:
            if asset.device_ref.strip() or asset.id in chosen:
                continue
            candidates = by_name.get(asset.tag.casefold(), [])
            if own_org_only:
                candidates = [d for d in candidates if d.org_id in (None, asset.org_id)]
            claim(asset, candidates)

    return MatchResult(
        pairs=tuple((asset, chosen.get(asset.id)) for asset in assets),
        unmatched_devices=tuple(
            sorted(
                (d for d in devices if id(d) not in claimed),
                key=lambda d: (d.display_name.casefold(), d.device_id),
            )
        ),
    )


def _item_order(item: AssetConnectivity) -> tuple[int, bool, str]:
    return _RANK[item.state], not item.wrong_org, item.asset.tag


def _location_order(group: LocationGroup) -> tuple:
    return (
        *(-group.counts[state] for state in SEVERITY[:-1]),
        -group.wrong_org,
        group.location_name.casefold(),
    )


def build_connectivity_map(
    matches: MatchResult,
    now: datetime,
    thresholds: Thresholds,
    view: MapFilter | None = None,
) -> ConnectivityMap:
    """Group assets by org (by name), then by location (worst first).

    Within a location, assets run worst state first, wrong-org matches
    first within a state, then by tag. The state and wrong-org filters list
    only matching assets and drop locations without any; counts and totals
    still cover every asset in the org filter, so the tabs keep their numbers.
    Devices no asset claimed are listed under their org when no state or
    wrong-org filter is on.
    """
    view = view or MapFilter()
    org_names: dict[int, str] = {}
    by_place: dict[tuple[int, int], list[AssetConnectivity]] = {}
    for asset, device in matches.pairs:
        if view.org_id is not None and asset.org_id != view.org_id:
            continue
        state = (
            classify(device.last_check_in, now, thresholds)
            if device is not None
            else ConnectivityState.NOT_IN_INTUNE
        )
        org_names[asset.org_id] = asset.org_name
        by_place.setdefault((asset.org_id, asset.location_id), []).append(
            AssetConnectivity(asset, device, state)
        )

    unmatched: dict[int, list[IntuneDevice]] = {}
    if not view.narrowed:
        for device in matches.unmatched_devices:
            if device.org_id is None or view.org_id not in (None, device.org_id):
                continue
            org_names.setdefault(device.org_id, device.org_name)
            unmatched.setdefault(device.org_id, []).append(device)

    totals: Counter[ConnectivityState] = Counter()
    wrong_org_total = 0
    locations: dict[int, list[LocationGroup]] = {}
    for (org_id, location_id), items in by_place.items():
        counts = Counter(item.state for item in items)
        wrong_org = sum(item.wrong_org for item in items)
        totals.update(counts)
        wrong_org_total += wrong_org
        shown = [item for item in items if view.shows(item)]
        if not shown:
            continue
        first = items[0].asset
        locations.setdefault(org_id, []).append(
            LocationGroup(
                location_id=location_id,
                location_name=first.location_name,
                location_org=first.location_org,
                items=tuple(sorted(shown, key=_item_order)),
                counts={state: counts.get(state, 0) for state in SEVERITY},
                wrong_org=wrong_org,
            )
        )

    orgs = [
        OrgSection(
            org_id=org_id,
            org_name=org_names[org_id],
            locations=tuple(sorted(locations.get(org_id, []), key=_location_order)),
            unmatched_devices=tuple(unmatched.get(org_id, [])),
        )
        for org_id in org_names
        if locations.get(org_id) or unmatched.get(org_id)
    ]
    orgs.sort(key=lambda org: (org.org_name.casefold(), org.org_id))
    return ConnectivityMap(
        orgs=tuple(orgs),
        totals={state: totals.get(state, 0) for state in SEVERITY},
        wrong_org=wrong_org_total,
        total_assets=sum(totals.values()),
        filter=view,
    )
