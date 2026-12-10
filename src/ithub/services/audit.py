"""Read access to the audit log projection."""

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ithub.db.models import (
    Asset,
    AssetRequest,
    AuditLogEntry,
    IntuneGroup,
    Location,
    MetadataField,
    Org,
    User,
)
from ithub.domain.roles import Permission, Principal
from ithub.services.common import Page, paginate, require


def entity_history(
    session: Session, entity_type: str, entity_id: int
) -> list[AuditLogEntry]:
    """Return audit entries for one entity, newest first.

    Callers must check that the actor may see the entity before calling this.
    """
    query = (
        select(AuditLogEntry)
        .where(
            AuditLogEntry.entity_type == entity_type,
            AuditLogEntry.entity_id == entity_id,
        )
        .order_by(AuditLogEntry.occurred_at.desc(), AuditLogEntry.id.desc())
    )
    return list(session.scalars(query))


_REFERENCE_KEYS = {
    "org_id": (Org, "name"),
    "target_org_id": (Org, "name"),
    "location_id": (Location, "name"),
    "target_location_id": (Location, "name"),
    "owner_id": (User, "username"),
    "assignee_id": (User, "username"),
    "asset_id": (Asset, "asset_tag"),
}

_ENTITY_LABELS = {
    "asset": (Asset, "asset_tag"),
    "request": (AssetRequest, "title"),
    "org": (Org, "name"),
    "location": (Location, "name"),
    "metadata_field": (MetadataField, "label"),
    "user": (User, "username"),
    "intune_group": (IntuneGroup, "label"),
}


def reference_labels(
    session: Session, entries: Iterable[AuditLogEntry]
) -> dict[str, dict]:
    """Map id-valued change keys (org_id, owner_id, ...) to display names.

    Returns ``{key: {id: label}}`` so history views can show names instead of ids.
    """
    wanted: dict[str, set[Any]] = {key: set() for key in _REFERENCE_KEYS}
    for entry in entries:
        for key, value in (entry.changes or {}).items():
            if key not in wanted:
                continue
            values = (
                (value.get("from"), value.get("to"))
                if isinstance(value, dict)
                else (value,)
            )
            wanted[key].update(v for v in values if isinstance(v, int))
    labels: dict[str, dict] = {}
    for key, ids in wanted.items():
        if not ids:
            continue
        model, attribute = _REFERENCE_KEYS[key]
        rows = session.execute(
            select(model.id, getattr(model, attribute)).where(model.id.in_(ids))
        ).all()
        labels[key] = dict(rows)
    return labels


def entity_labels(
    session: Session, entries: Iterable[AuditLogEntry]
) -> dict[str, dict[int, str]]:
    """Map each entry's record to a display name: ``{entity_type: {id: label}}``."""
    wanted: dict[str, set[int]] = {}
    for entry in entries:
        wanted.setdefault(entry.entity_type, set()).add(entry.entity_id)
    labels: dict[str, dict[int, str]] = {}
    for entity_type, ids in wanted.items():
        if entity_type not in _ENTITY_LABELS:
            continue
        model, attribute = _ENTITY_LABELS[entity_type]
        rows = session.execute(
            select(model.id, getattr(model, attribute)).where(model.id.in_(ids))
        ).all()
        labels[entity_type] = dict(rows)
    return labels


class AuditService:
    """Browse the full audit log (IT staff only)."""

    def __init__(
        self, session: Session, principal: Principal, *, page_size: int = 50
    ) -> None:
        self._session = session
        self._principal = principal
        self._page_size = page_size

    def search(
        self, *, entity_type: str | None = None, page: int = 1
    ) -> Page[AuditLogEntry]:
        """Return one page of audit entries, newest first."""
        require(self._principal, Permission.AUDIT_VIEW)
        query = select(AuditLogEntry).order_by(
            AuditLogEntry.occurred_at.desc(), AuditLogEntry.id.desc()
        )
        if entity_type:
            query = query.where(AuditLogEntry.entity_type == entity_type)
        return paginate(self._session, query, page, self._page_size)
