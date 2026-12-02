"""Installation location list maintenance (managers and administrators)."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from ithub.db.models import Location
from ithub.domain.events import LocationCreated, LocationUpdated
from ithub.domain.roles import Permission, Principal
from ithub.events.outbox import record_event
from ithub.services.common import NotFoundError, ValidationError, clean, diff, require

_FIELDS = ("name", "site", "building", "room")
_LIMITS = {"name": 120, "site": 120, "building": 120, "room": 60}


class LocationService:
    """Maintain the pre-configured list of installation locations."""

    def __init__(self, session: Session, principal: Principal) -> None:
        self._session = session
        self._principal = principal

    def list(self, *, include_inactive: bool = False) -> list[Location]:
        """Return locations ordered by name; any signed-in user may list them."""
        query = select(Location).order_by(Location.name)
        if not include_inactive:
            query = query.where(Location.active.is_(True))
        return list(self._session.scalars(query))

    def get(self, location_id: int) -> Location:
        """Return one location or raise NotFoundError."""
        location = self._session.get(Location, location_id)
        if location is None:
            raise NotFoundError("Location not found.")
        return location

    def create(
        self, *, name: str, site: str = "", building: str = "", room: str = ""
    ) -> Location:
        """Add a location to the list."""
        require(self._principal, Permission.LOCATION_MANAGE)
        values = self._clean(name=name, site=site, building=building, room=room)
        self._validate(values, location_id=None)
        location = Location(**values)
        self._session.add(location)
        self._session.flush()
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
        site: str = "",
        building: str = "",
        room: str = "",
    ) -> Location:
        """Edit a location's details."""
        require(self._principal, Permission.LOCATION_MANAGE)
        location = self.get(location_id)
        values = self._clean(name=name, site=site, building=building, room=room)
        self._validate(values, location_id=location.id)
        changes = diff({f: getattr(location, f) for f in _FIELDS}, values)
        if changes:
            for field, value in values.items():
                setattr(location, field, value)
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
        location = self.get(location_id)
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

    @staticmethod
    def _clean(**raw: str) -> dict[str, str]:
        return {field: clean(raw[field], _LIMITS[field]) for field in _FIELDS}

    def _validate(self, values: dict[str, str], *, location_id: int | None) -> None:
        if not values["name"]:
            raise ValidationError({"name": "Name is required."})
        query = select(Location.id).where(Location.name == values["name"])
        if location_id is not None:
            query = query.where(Location.id != location_id)
        if self._session.scalar(query) is not None:
            raise ValidationError({"name": "Another location already uses this name."})
