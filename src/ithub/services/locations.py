"""Installation location list maintenance (managers and administrators).

A location belongs to one org or, with no org, is shared by every org.
Administrators maintain every location; managers maintain their own org's.
"""

from __future__ import annotations

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ithub.db.models import Asset, Location, Org
from ithub.domain.events import LocationCreated, LocationUpdated
from ithub.domain.policies import can_manage_location, location_fits_org
from ithub.domain.roles import Permission, Principal
from ithub.events.outbox import record_event
from ithub.services.common import (
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
    diff,
    flush_or_invalid,
    require,
    text_field,
)

_TEXT_FIELDS = ("name", "site", "building", "room")
_FIELDS = (*_TEXT_FIELDS, "org_id")
_LIMITS = {"name": 120, "site": 120, "building": 120, "room": 60}
_TAKEN_IN_ORG = "Another location in this org, or a shared one, uses this name."
_TAKEN_ANYWHERE = "Another location already uses this name."


class LocationService:
    """Maintain the pre-configured list of installation locations."""

    def __init__(self, session: Session, principal: Principal) -> None:
        self._session = session
        self._principal = principal

    # Queries --------------------------------------------------------------

    def list(self, *, include_inactive: bool = False) -> list[Location]:
        """Return every location ordered by name; any signed-in user may list them."""
        return list(self._session.scalars(self._query(include_inactive)))

    def for_org(
        self, org_id: int | None, *, include_inactive: bool = False
    ) -> list[Location]:
        """Return the locations an asset of ``org_id`` may use: its own and shared.

        With no org, every location is returned.
        """
        query = self._query(include_inactive)
        if org_id is not None:
            query = query.where(
                or_(Location.org_id.is_(None), Location.org_id == org_id)
            )
        return list(self._session.scalars(query))

    def options(self, org_id: int | None, *, keep: int | None = None) -> list[Location]:
        """Return active locations for ``org_id``, for a picker.

        ``keep`` is a location already chosen (say, an asset's current one); it
        stays in the list while it fits the org, even if it has been deactivated.
        """
        locations = self.for_org(org_id)
        if keep is not None and all(location.id != keep for location in locations):
            current = self._session.get(Location, keep)
            if current is not None and (
                org_id is None or location_fits_org(current.org_id, org_id)
            ):
                locations.append(current)
        return locations

    def maintained(self) -> list[Location]:
        """Return the Locations page list, inactive included.

        Administrators see every location; managers see their own org's and the
        shared ones.
        """
        require(self._principal, Permission.LOCATION_MANAGE)
        if self._principal.can(Permission.LOCATION_MANAGE_ALL):
            return self.list(include_inactive=True)
        query = self._query(include_inactive=True)
        mine = Location.org_id.is_(None)
        if self._principal.org_id is not None:
            mine = or_(mine, Location.org_id == self._principal.org_id)
        return list(self._session.scalars(query.where(mine)))

    def get(self, location_id: int) -> Location:
        """Return one location or raise NotFoundError."""
        location = self._session.get(Location, location_id)
        if location is None:
            raise NotFoundError("Location not found.")
        return location

    def get_editable(self, location_id: int) -> Location:
        """Return a location the principal may change, or raise."""
        location = self.get(location_id)
        self._require_manage(location.org_id)
        return location

    def can_manage(self, org_id: int | None) -> bool:
        """Return True when the principal may add or change locations of ``org_id``."""
        return can_manage_location(self._principal, org_id)

    def can_add(self) -> bool:
        """Return True when the principal may add a location to some org."""
        return self.can_manage(self._principal.org_id)

    def assignable_orgs(self, current: Location | None = None) -> list[Org]:
        """Return the orgs the principal may place a location in.

        Administrators get every active org (plus the location's current org,
        even if inactive); managers get only their own org.
        """
        require(self._principal, Permission.LOCATION_MANAGE)
        if self._principal.can(Permission.LOCATION_MANAGE_ALL):
            orgs = list(
                self._session.scalars(
                    select(Org).where(Org.active.is_(True)).order_by(Org.name)
                )
            )
            if current is not None and current.org is not None:
                if all(org.id != current.org_id for org in orgs):
                    orgs.append(current.org)
            return orgs
        if self._principal.org_id is None:
            return []
        org = self._session.get(Org, self._principal.org_id)
        return [org] if org is not None else []

    # Commands -------------------------------------------------------------

    def create(
        self,
        *,
        name: str,
        site: str = "",
        building: str = "",
        room: str = "",
        org_id: int | None = None,
    ) -> Location:
        """Add a location to ``org_id``, or a shared one when it is None."""
        require(self._principal, Permission.LOCATION_MANAGE)
        self._require_manage(org_id)
        values = self._validate(
            {"name": name, "site": site, "building": building, "room": room},
            org_id=org_id,
            current=None,
        )
        location = Location(**values)
        self._session.add(location)
        flush_or_invalid(self._session, {"name": _taken_message(org_id)})
        record_event(
            self._session,
            LocationCreated(
                entity_id=location.id, actor_id=self._principal.id, changes=values
            ),
        )
        self._session.commit()
        return location

    def update(
        self,
        location_id: int,
        *,
        name: str,
        org_id: int | None,
        site: str = "",
        building: str = "",
        room: str = "",
    ) -> Location:
        """Edit a location's details or move it to another org (or make it shared)."""
        require(self._principal, Permission.LOCATION_MANAGE)
        location = self.get_editable(location_id)
        self._require_manage(org_id)
        values = self._validate(
            {"name": name, "site": site, "building": building, "room": room},
            org_id=org_id,
            current=location,
        )
        changes = diff({f: getattr(location, f) for f in _FIELDS}, values)
        if changes:
            for field, value in values.items():
                setattr(location, field, value)
            flush_or_invalid(self._session, {"name": _taken_message(org_id)})
            record_event(
                self._session,
                LocationUpdated(
                    entity_id=location.id, actor_id=self._principal.id, changes=changes
                ),
            )
            self._session.commit()
        return location

    def set_active(self, location_id: int, active: bool) -> Location:
        """Deactivate or reactivate; inactive locations cannot be picked for assets."""
        require(self._principal, Permission.LOCATION_MANAGE)
        location = self.get_editable(location_id)
        if location.active != active:
            changes = diff({"active": location.active}, {"active": active})
            location.active = active
            record_event(
                self._session,
                LocationUpdated(
                    entity_id=location.id, actor_id=self._principal.id, changes=changes
                ),
            )
            self._session.commit()
        return location

    # Validation -----------------------------------------------------------

    def _query(self, include_inactive: bool):
        query = select(Location).order_by(Location.name)
        if not include_inactive:
            query = query.where(Location.active.is_(True))
        return query

    def _require_manage(self, org_id: int | None) -> None:
        if not self.can_manage(org_id):
            raise PermissionDeniedError(
                "Managers can only change locations in their own org."
            )

    def _validate(
        self,
        raw: dict[str, str],
        *,
        org_id: int | None,
        current: Location | None,
    ) -> dict[str, str | int | None]:
        errors: dict[str, str] = {}
        values: dict[str, str | int | None] = {
            field: text_field(
                errors,
                field,
                raw[field],
                max_length=_LIMITS[field],
                required=field == "name",
                required_message="Name is required.",
            )
            for field in _TEXT_FIELDS
        }
        values["org_id"] = org_id
        if org_id is not None:
            org = self._session.get(Org, org_id)
            unchanged = current is not None and current.org_id == org_id
            if org is None or (not org.active and not unchanged):
                errors["org_id"] = "Pick an active org."
            elif current is not None and not unchanged:
                if count := self._assets_outside(current.id, org_id):
                    noun = "asset" if count == 1 else "assets"
                    errors["org_id"] = (
                        f"{count} {noun} from other orgs are installed here. "
                        "Move them first, or keep the location shared."
                    )
        if "name" not in errors and "org_id" not in errors:
            if self._name_taken(str(values["name"]), org_id, current):
                errors["name"] = _taken_message(org_id)
        if errors:
            raise ValidationError(errors)
        return values

    def _assets_outside(self, location_id: int, org_id: int) -> int:
        """Count assets at ``location_id`` belonging to another org than ``org_id``."""
        query = select(func.count(Asset.id)).where(
            Asset.location_id == location_id, Asset.org_id != org_id
        )
        return self._session.scalar(query) or 0

    def _name_taken(
        self, name: str, org_id: int | None, current: Location | None
    ) -> bool:
        """Return True when the name would repeat in some org's location picker.

        An org's location must not share a name with another location of that
        org or a shared one; a shared location must not share one with any.
        """
        query = select(Location.id).where(
            func.casefold(Location.name) == name.casefold()
        )
        if org_id is not None:
            query = query.where(
                or_(Location.org_id.is_(None), Location.org_id == org_id)
            )
        if current is not None:
            query = query.where(Location.id != current.id)
        return self._session.scalar(query.limit(1)) is not None


def _taken_message(org_id: int | None) -> str:
    return _TAKEN_ANYWHERE if org_id is None else _TAKEN_IN_ORG
