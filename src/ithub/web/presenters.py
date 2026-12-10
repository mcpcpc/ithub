"""Turn audit entries into plain-language history for people, not databases."""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ithub.db.models import AuditLogEntry
from ithub.domain.assets import AssetStatus
from ithub.domain.intune import ExemptReason
from ithub.domain.metadata import FieldType
from ithub.domain.requests import RequestStatus, RequestType
from ithub.domain.roles import Role

_KEY_LABELS = {
    "asset_tag": "Asset tag",
    "name": "Name",
    "status": "Status",
    "org_id": "Org",
    "location_id": "Location",
    "owner_id": "Owner",
    "assignee_id": "Assignee",
    "request_type": "Type",
    "title": "Summary",
    "asset_id": "Asset",
    "target_org_id": "Move to org",
    "target_location_id": "Move to location",
    "code": "Code",
    "site": "Site",
    "building": "Building",
    "room": "Room",
    "active": "Active",
    "key": "Key",
    "label": "Label",
    "field_type": "Field type",
    "required": "Required",
    "choices": "Options",
    "sort_order": "Display order",
    "username": "Username",
    "role": "Role",
    "display_name": "Display name",
    "email": "Email",
    "intune_managed": "Managed by Intune",
    "intune_exempt_reason": "Why not managed",
    "intune_exempt_note": "Note",
    "intune_device": "Intune device",
    "matched_by": "Matched by",
    "object_id": "Group object ID",
}
_HIDDEN_KEYS = frozenset({"comment_id"})

_SUMMARIES = {
    "AssetCreated": "created the asset",
    "AssetUpdated": "updated the asset",
    "OrgCreated": "created the org",
    "OrgUpdated": "updated the org",
    "LocationCreated": "added the location",
    "LocationUpdated": "updated the location",
    "MetadataFieldDefined": "defined the field",
    "MetadataFieldUpdated": "updated the field",
    "UserCreated": "created the account",
    "UserUpdated": "updated the account",
    "UserPasswordChanged": "changed the password",
    "RequestSubmitted": "submitted the request",
    "RequestAssigned": "changed the assignee",
    "RequestStatusChanged": "changed the status",
    "RequestCommented": "added a comment",
    "AssetDeviceLinked": "linked an Intune device",
    "AssetDeviceUnlinked": "unlinked the Intune device",
    "IntuneGroupAdded": "added the Intune group",
    "IntuneGroupUpdated": "updated the Intune group",
}

_ENTITY_NOUNS = {
    "asset": "Asset",
    "request": "Request",
    "org": "Org",
    "location": "Location",
    "metadata_field": "Field",
    "user": "User",
    "intune_group": "Intune group",
}

_ENTITY_URLS = {"asset": "/assets/{id}", "request": "/requests/{id}"}


@dataclass(frozen=True)
class ChangeLine:
    """One field in a history entry; ``before`` is None for recorded values."""

    label: str
    before: str | None
    after: str


@dataclass(frozen=True)
class HistoryItem:
    """A presented audit entry."""

    when: datetime
    actor: str
    summary: str
    lines: list[ChangeLine]
    record: str | None = None
    record_url: str | None = None
    collapsed: bool = False


def _enum_label(enum_class: type, value: Any) -> str | None:
    try:
        return enum_class(value).label
    except ValueError:
        return None


def format_value(
    key: str, value: Any, entity_type: str, labels: Mapping[str, Mapping]
) -> str:
    """Render one stored value the way a person would say it."""
    if value is None or value == "" or value == []:
        return "—"
    if key in labels and value in labels[key]:
        return str(labels[key][value])
    if key == "status":
        enum_class = RequestStatus if entity_type == "request" else AssetStatus
        return _enum_label(enum_class, value) or str(value)
    enum_for_key = {
        "intune_exempt_reason": ExemptReason,
        "request_type": RequestType,
        "field_type": FieldType,
        "role": Role,
    }
    if key in enum_for_key:
        return _enum_label(enum_for_key[key], value) or str(value)
    if value is True:
        return "Yes"
    if value is False:
        return "No"
    if isinstance(value, list):
        return ", ".join(str(item) for item in value)
    return str(value)


def _label_for(key: str, field_labels: Mapping[str, str]) -> str:
    if key.startswith("custom."):
        custom_key = key.removeprefix("custom.")
        return field_labels.get(custom_key, custom_key.replace("_", " ").capitalize())
    return _KEY_LABELS.get(key, key.replace("_", " ").capitalize())


def _summary(entry: AuditLogEntry) -> str:
    if entry.event_type == "RequestAssigned":
        change = (entry.changes or {}).get("assignee_id", {})
        if isinstance(change, dict) and change.get("to") is None:
            return "unassigned the request"
    if entry.event_type == "UserUpdated":
        change = (entry.changes or {}).get("active")
        if isinstance(change, dict):
            return (
                "reactivated the account"
                if change.get("to")
                else "deactivated the account"
            )
    if entry.event_type == "AssetUpdated" and set(entry.changes or {}) <= {
        "intune_managed",
        "intune_exempt_reason",
        "intune_exempt_note",
    }:
        change = (entry.changes or {}).get("intune_managed")
        if isinstance(change, dict):
            return (
                "expects it in Intune again"
                if change.get("to")
                else "marked it not managed by Intune"
            )
    if entry.event_type in {
        "OrgUpdated",
        "LocationUpdated",
        "MetadataFieldUpdated",
        "IntuneGroupUpdated",
    }:
        change = (entry.changes or {}).get("active")
        if isinstance(change, dict) and len(entry.changes) == 1:
            noun = _ENTITY_NOUNS.get(entry.entity_type, "record").lower()
            return f"{'reactivated' if change.get('to') else 'deactivated'} the {noun}"
    if entry.event_type in _SUMMARIES:
        return _SUMMARIES[entry.event_type]
    words = re.findall(r"[A-Z][a-z]*", entry.event_type)
    return " ".join(word.lower() for word in words) or entry.event_type


def present_history(
    entries: Iterable[AuditLogEntry],
    labels: Mapping[str, Mapping],
    field_labels: Mapping[str, str] | None = None,
    records: Mapping[str, Mapping[int, str]] | None = None,
) -> list[HistoryItem]:
    """Convert audit entries into readable items (newest first, as given)."""
    field_labels = field_labels or {}
    items = []
    for entry in entries:
        lines = []
        is_creation = entry.event_type in {
            "AssetCreated",
            "OrgCreated",
            "LocationCreated",
            "MetadataFieldDefined",
            "UserCreated",
            "RequestSubmitted",
            "IntuneGroupAdded",
        }
        for key, value in sorted((entry.changes or {}).items()):
            if key in _HIDDEN_KEYS:
                continue
            label = _label_for(key, field_labels)
            if isinstance(value, dict) and value.get("changed") is True:
                lines.append(ChangeLine(label, None, "changed"))
            elif isinstance(value, dict) and "to" in value:
                lines.append(
                    ChangeLine(
                        label,
                        format_value(key, value.get("from"), entry.entity_type, labels),
                        format_value(key, value.get("to"), entry.entity_type, labels),
                    )
                )
            elif not (is_creation and value in (None, "", [])):
                lines.append(
                    ChangeLine(
                        label, None, format_value(key, value, entry.entity_type, labels)
                    )
                )
        record = record_url = None
        if records is not None:
            name = records.get(entry.entity_type, {}).get(entry.entity_id)
            noun = _ENTITY_NOUNS.get(entry.entity_type, entry.entity_type)
            if entry.entity_type == "request":
                record = f"{noun} #{entry.entity_id}"
            else:
                record = f"{noun} {name}" if name else f"{noun} {entry.entity_id}"
            template = _ENTITY_URLS.get(entry.entity_type)
            record_url = template.format(id=entry.entity_id) if template else None
        items.append(
            HistoryItem(
                when=entry.occurred_at,
                actor=entry.actor.username if entry.actor else "System",
                summary=_summary(entry),
                lines=lines,
                record=record,
                record_url=record_url,
                collapsed=is_creation and len(lines) > 4,
            )
        )
    return items
