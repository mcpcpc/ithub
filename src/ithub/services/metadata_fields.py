"""Custom metadata field definitions (administrators only)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ithub.db.models import MetadataField
from ithub.domain.events import MetadataFieldDefined, MetadataFieldUpdated
from ithub.domain.metadata import (
    FieldDefinition,
    FieldType,
    slugify_key,
    validate_choices,
    validate_field_key,
)
from ithub.domain.roles import Permission, Principal
from ithub.events.outbox import record_event
from ithub.services.common import (
    NotFoundError,
    ValidationError,
    diff,
    flush_or_invalid,
    require,
    text_field,
)


def to_definition(field: MetadataField) -> FieldDefinition:
    """Convert a stored field into the domain definition used for validation."""
    return FieldDefinition(
        key=field.key,
        label=field.label,
        field_type=FieldType(field.field_type),
        required=field.required,
        choices=tuple(field.choices or ()),
    )


class MetadataFieldService:
    """Define, edit and retire the custom fields shown on every asset."""

    def __init__(self, session: Session, principal: Principal) -> None:
        self._session = session
        self._principal = principal

    def list(self, *, include_inactive: bool = False) -> list[MetadataField]:
        """Return fields in display order; any signed-in user may list them."""
        query = select(MetadataField).order_by(
            MetadataField.sort_order, MetadataField.label
        )
        if not include_inactive:
            query = query.where(MetadataField.active.is_(True))
        return list(self._session.scalars(query))

    def active_definitions(self) -> list[FieldDefinition]:
        """Return active fields as domain definitions, in display order."""
        return [to_definition(field) for field in self.list()]

    def get(self, field_id: int) -> MetadataField:
        """Return one field or raise NotFoundError."""
        field = self._session.get(MetadataField, field_id)
        if field is None:
            raise NotFoundError("Field not found.")
        return field

    def create(
        self,
        *,
        label: str,
        field_type: str,
        key: str = "",
        required: bool = False,
        choices: tuple[str, ...] = (),
        sort_order: int = 0,
    ) -> MetadataField:
        """Define a new field. ``key`` defaults to a slug of ``label``."""
        require(self._principal, Permission.FIELD_MANAGE)
        errors: dict[str, str] = {}
        label = text_field(
            errors,
            "label",
            label,
            max_length=120,
            required=True,
            required_message="Label is required.",
        )
        key = slugify_key(key or label)
        if key_error := validate_field_key(key):
            errors["key"] = key_error
        elif self._session.scalar(
            select(MetadataField.id).where(MetadataField.key == key)
        ):
            errors["key"] = "Another field already uses this key."
        try:
            resolved_type = FieldType(field_type)
        except ValueError:
            errors["field_type"] = "Pick a field type."
        else:
            if choices_error := validate_choices(resolved_type, choices):
                errors["choices"] = choices_error
        if errors:
            raise ValidationError(errors)
        field = MetadataField(
            key=key,
            label=label,
            field_type=resolved_type.value,
            required=required,
            choices=list(choices),
            sort_order=sort_order,
        )
        self._session.add(field)
        flush_or_invalid(self._session, {"key": "Another field already uses this key."})
        record_event(
            self._session,
            MetadataFieldDefined(
                entity_id=field.id,
                actor_id=self._principal.id,
                changes={
                    "key": key,
                    "label": label,
                    "field_type": field.field_type,
                    "required": required,
                    "choices": list(choices),
                },
            ),
        )
        self._session.commit()
        return field

    def update(
        self,
        field_id: int,
        *,
        label: str,
        required: bool,
        choices: tuple[str, ...] = (),
        sort_order: int = 0,
    ) -> MetadataField:
        """Edit a field's label, required flag, options and order (not key or type)."""
        require(self._principal, Permission.FIELD_MANAGE)
        field = self.get(field_id)
        errors: dict[str, str] = {}
        label = text_field(
            errors,
            "label",
            label,
            max_length=120,
            required=True,
            required_message="Label is required.",
        )
        if choices_error := validate_choices(FieldType(field.field_type), choices):
            errors["choices"] = choices_error
        if errors:
            raise ValidationError(errors)
        before = {
            "label": field.label,
            "required": field.required,
            "choices": list(field.choices or []),
            "sort_order": field.sort_order,
        }
        after = {
            "label": label,
            "required": required,
            "choices": list(choices),
            "sort_order": sort_order,
        }
        changes = diff(before, after)
        if changes:
            field.label, field.required = label, required
            field.choices, field.sort_order = list(choices), sort_order
            record_event(
                self._session,
                MetadataFieldUpdated(
                    entity_id=field.id, actor_id=self._principal.id, changes=changes
                ),
            )
            self._session.commit()
        return field

    def set_active(self, field_id: int, active: bool) -> MetadataField:
        """Retire or restore a field; values on existing assets are kept either way."""
        require(self._principal, Permission.FIELD_MANAGE)
        field = self.get(field_id)
        if field.active != active:
            changes = diff({"active": field.active}, {"active": active})
            field.active = active
            record_event(
                self._session,
                MetadataFieldUpdated(
                    entity_id=field.id, actor_id=self._principal.id, changes=changes
                ),
            )
            self._session.commit()
        return field
