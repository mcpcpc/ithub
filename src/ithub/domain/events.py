"""Domain events emitted by every state change, plus (de)serialization.

Events carry identifiers and change sets only. They must never include
passwords or personal details (names, email addresses) because they are
persisted to the outbox and the audit log.
"""

import dataclasses
import uuid
from datetime import datetime
from typing import Any, ClassVar

from ithub.timeutil import utcnow


def _new_event_id() -> str:
    return uuid.uuid4().hex


@dataclasses.dataclass(frozen=True, kw_only=True)
class DomainEvent:
    """Base event; ``changes`` holds created values or ``{"from", "to"}`` diffs."""

    entity_type: ClassVar[str] = ""

    entity_id: int
    actor_id: int | None
    changes: dict[str, Any] = dataclasses.field(default_factory=dict)
    event_id: str = dataclasses.field(default_factory=_new_event_id)
    occurred_at: datetime = dataclasses.field(default_factory=utcnow)

    @classmethod
    def event_type(cls) -> str:
        """Return the stable name used to persist this event type."""
        return cls.__name__


_REGISTRY: dict[str, type[DomainEvent]] = {}


def _register(cls: type[DomainEvent]) -> type[DomainEvent]:
    _REGISTRY[cls.event_type()] = cls
    return cls


# Assets -----------------------------------------------------------------


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class AssetCreated(DomainEvent):
    """An asset record was created."""

    entity_type: ClassVar[str] = "asset"


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class AssetUpdated(DomainEvent):
    """An asset record changed (including status changes such as retirement)."""

    entity_type: ClassVar[str] = "asset"


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class AssetDeviceLinked(DomainEvent):
    """An asset was linked to an Intune device, by serial number or by hand."""

    entity_type: ClassVar[str] = "asset"


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class AssetDeviceUnlinked(DomainEvent):
    """An asset's link to an Intune device was removed."""

    entity_type: ClassVar[str] = "asset"


# Intune groups ----------------------------------------------------------


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class IntuneGroupAdded(DomainEvent):
    """An Entra device group was mapped to an org."""

    entity_type: ClassVar[str] = "intune_group"


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class IntuneGroupUpdated(DomainEvent):
    """An Intune group was deactivated or reactivated."""

    entity_type: ClassVar[str] = "intune_group"


# Orgs -------------------------------------------------------------------


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class OrgCreated(DomainEvent):
    """An org was created."""

    entity_type: ClassVar[str] = "org"


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class OrgUpdated(DomainEvent):
    """An org was renamed, recoded, deactivated or reactivated."""

    entity_type: ClassVar[str] = "org"


# Locations --------------------------------------------------------------


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class LocationCreated(DomainEvent):
    """An installation location was added."""

    entity_type: ClassVar[str] = "location"


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class LocationUpdated(DomainEvent):
    """An installation location was edited, deactivated or reactivated."""

    entity_type: ClassVar[str] = "location"


# Metadata fields --------------------------------------------------------


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class MetadataFieldDefined(DomainEvent):
    """An administrator defined a new custom metadata field."""

    entity_type: ClassVar[str] = "metadata_field"


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class MetadataFieldUpdated(DomainEvent):
    """A custom field definition was edited, deactivated or reactivated."""

    entity_type: ClassVar[str] = "metadata_field"


# Users ------------------------------------------------------------------


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class UserCreated(DomainEvent):
    """A user account was created."""

    entity_type: ClassVar[str] = "user"


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class UserUpdated(DomainEvent):
    """A user's role, org or status changed; profile edits list field names only."""

    entity_type: ClassVar[str] = "user"


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class UserPasswordChanged(DomainEvent):
    """A password was reset by an administrator or changed by its owner."""

    entity_type: ClassVar[str] = "user"


# Requests ---------------------------------------------------------------


@dataclasses.dataclass(frozen=True, kw_only=True)
class _RequestEvent(DomainEvent):
    """Base for request events; carries the parties to notify."""

    entity_type: ClassVar[str] = "request"

    requester_id: int
    assignee_id: int | None = None


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class RequestSubmitted(_RequestEvent):
    """A user submitted a new asset request."""


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class RequestAssigned(_RequestEvent):
    """A request was assigned to (or unassigned from) a technician."""


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class RequestStatusChanged(_RequestEvent):
    """A request moved to a new status."""


@_register
@dataclasses.dataclass(frozen=True, kw_only=True)
class RequestCommented(_RequestEvent):
    """Someone commented on a request; ``changes`` holds the comment id only."""


RequestEvent = _RequestEvent


def serialize(event: DomainEvent) -> tuple[str, dict[str, Any]]:
    """Return ``(event_type, json_payload)`` for persisting ``event``."""
    payload = dataclasses.asdict(event)
    payload["occurred_at"] = event.occurred_at.isoformat()
    return event.event_type(), payload


def deserialize(event_type: str, payload: dict[str, Any]) -> DomainEvent:
    """Rebuild an event from ``serialize`` output; raise KeyError for unknown types."""
    cls = _REGISTRY[event_type]
    data = dict(payload)
    data["occurred_at"] = datetime.fromisoformat(data["occurred_at"])
    return cls(**data)


def registered_event_types() -> list[str]:
    """Return every registered event type name, sorted."""
    return sorted(_REGISTRY)
