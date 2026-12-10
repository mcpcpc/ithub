"""Asset records: search, create, update and history."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from ithub.db.models import Asset, AuditLogEntry, Location, Org, User
from ithub.domain.assets import AssetStatus, normalize_asset_tag, validate_asset_tag
from ithub.domain.events import AssetCreated, AssetUpdated
from ithub.domain.intune import ExemptReason
from ithub.domain.metadata import (
    FieldDefinition,
    MetadataValidationError,
    merge_custom_fields,
    normalize_mac,
    validate_values,
)
from ithub.domain.policies import asset_scope, can_view_asset, location_fits_org
from ithub.domain.roles import Permission, Principal
from ithub.events.outbox import record_event
from ithub.services.audit import entity_history
from ithub.services.common import (
    ConflictError,
    NotFoundError,
    Page,
    ValidationError,
    diff,
    paginate,
    require,
    text_field,
)
from ithub.services.metadata_fields import MetadataFieldService

CUSTOM_FIELD_PREFIX = "cf_"


@dataclass(frozen=True)
class AssetInput:
    """Values submitted when creating or editing an asset."""

    asset_tag: str
    name: str
    status: str
    org_id: int | None
    location_id: int | None
    owner_id: int | None = None
    custom_fields: Mapping[str, Any] = field(default_factory=dict)
    # True when custom_fields lists only the fields being set (CSV import), so a
    # yes/no field missing from it stays unset instead of becoming "no".
    partial_custom_fields: bool = False


@dataclass(frozen=True)
class AssetFilters:
    """Search criteria for the asset list."""

    q: str = ""
    org_id: int | None = None
    location_id: int | None = None
    status: str | None = None
    owner_id: int | None = None


def _snapshot(asset: Asset) -> dict[str, Any]:
    """Flatten an asset into comparable values for change tracking."""
    core = {
        "asset_tag": asset.asset_tag,
        "name": asset.name,
        "status": asset.status,
        "org_id": asset.org_id,
        "location_id": asset.location_id,
        "owner_id": asset.owner_id,
    }
    return _flatten(core, asset.custom_fields or {})


def intune_values(asset: Asset) -> dict[str, Any]:
    """Return an asset's Intune expectation as comparable values."""
    return {
        "intune_managed": asset.intune_managed,
        "intune_exempt_reason": asset.intune_exempt_reason,
        "intune_exempt_note": asset.intune_exempt_note,
    }


def validate_intune_management(
    managed: bool, reason: str = "", note: str = ""
) -> dict[str, Any]:
    """Return clean Intune-flag values or raise ValidationError.

    Not managed needs a reason; expected-in-Intune clears reason and note.
    """
    if managed:
        return {
            "intune_managed": True,
            "intune_exempt_reason": "",
            "intune_exempt_note": "",
        }
    errors: dict[str, str] = {}
    reason = (reason or "").strip()
    if reason not in {r.value for r in ExemptReason}:
        errors["intune_exempt_reason"] = "Pick why it isn't managed by Intune."
    note = text_field(errors, "intune_exempt_note", note, max_length=200)
    if errors:
        raise ValidationError(errors)
    return {
        "intune_managed": False,
        "intune_exempt_reason": reason,
        "intune_exempt_note": note,
    }


def _flatten(core: Mapping[str, Any], custom: Mapping[str, Any]) -> dict[str, Any]:
    """Combine core values and ``custom.<key>`` values into one comparable dict."""
    values = dict(core)
    for key, value in custom.items():
        values[f"custom.{key}"] = value
    return values


class AssetService:
    """All asset operations, enforcing RBAC and org-scoped visibility."""

    def __init__(
        self,
        session: Session,
        principal: Principal,
        *,
        page_size: int = 50,
        definitions: Sequence[FieldDefinition] | None = None,
    ) -> None:
        """``definitions`` fixes the metadata fields to validate against.

        Bulk operations pass them so they are read once; by default they are
        read afresh for every validation.
        """
        self._session = session
        self._principal = principal
        self._page_size = page_size
        self._fields = MetadataFieldService(session, principal)
        self._definitions = list(definitions) if definitions is not None else None

    # Queries --------------------------------------------------------------

    def search(self, filters: AssetFilters, page: int = 1) -> Page[Asset]:
        """Return one page of visible assets matching ``filters``, ordered by tag."""
        require(self._principal, Permission.ASSET_VIEW)
        return paginate(self._session, self._filtered(filters), page, self._page_size)

    def matching(self, filters: AssetFilters) -> list[Asset]:
        """Return every visible asset matching ``filters``, ordered by tag."""
        require(self._principal, Permission.ASSET_VIEW)
        return list(self._session.scalars(self._filtered(filters)).unique())

    def _filtered(self, filters: AssetFilters):
        """Build the ordered query for visible assets matching ``filters``."""
        query = self._visible(select(Asset)).order_by(Asset.asset_tag)
        if term := filters.q.strip().casefold():
            values = func.json_each(Asset.custom_fields).table_valued("value")
            in_custom = (
                select(1)
                .select_from(values)
                .where(
                    func.casefold(cast(values.c.value, String)).contains(
                        term, autoescape=True
                    )
                )
                .exists()
            )
            query = query.where(
                or_(
                    func.casefold(Asset.asset_tag).contains(term, autoescape=True),
                    func.casefold(Asset.name).contains(term, autoescape=True),
                    in_custom,
                )
            )
        if filters.org_id is not None:
            query = query.where(Asset.org_id == filters.org_id)
        if filters.location_id is not None:
            query = query.where(Asset.location_id == filters.location_id)
        if filters.status:
            query = query.where(Asset.status == filters.status)
        if filters.owner_id is not None:
            query = query.where(Asset.owner_id == filters.owner_id)
        return query

    def owned_by_me(self) -> list[Asset]:
        """Return assets whose owner is the current principal."""
        query = (
            select(Asset)
            .where(Asset.owner_id == self._principal.id)
            .order_by(Asset.asset_tag)
        )
        return list(self._session.scalars(query))

    def get(self, asset_id: int) -> Asset:
        """Return a visible asset or raise NotFoundError (also when hidden by scope)."""
        require(self._principal, Permission.ASSET_VIEW)
        asset = self._session.get(Asset, asset_id)
        if asset is None or not can_view_asset(
            self._principal, org_id=asset.org_id, owner_id=asset.owner_id
        ):
            raise NotFoundError("Asset not found.")
        return asset

    def get_by_tag(self, tag: str) -> Asset:
        """Return a visible asset by its tag or raise NotFoundError."""
        asset_id = self._session.scalar(
            select(Asset.id).where(Asset.asset_tag == normalize_asset_tag(tag))
        )
        if asset_id is None:
            raise NotFoundError("Asset not found.")
        return self.get(asset_id)

    def find_exact(self, term: str) -> Asset | None:
        """Return the one visible asset whose tag or metadata value equals ``term``.

        Used by the header search: an exact tag wins; otherwise a metadata value
        (serial, MAC in any accepted format, IP) must match exactly one asset.
        """
        term = term.strip()
        if not term:
            return None
        try:
            return self.get_by_tag(term)
        except NotFoundError:
            pass
        candidates = {term.casefold()}
        try:
            candidates.add(normalize_mac(term).casefold())
        except ValueError:
            pass
        values = func.json_each(Asset.custom_fields).table_valued("value")
        matches_value = (
            select(1)
            .select_from(values)
            .where(func.casefold(cast(values.c.value, String)).in_(candidates))
            .exists()
        )
        matches = self._session.scalars(
            self._visible(select(Asset)).where(matches_value).limit(2)
        ).all()
        return matches[0] if len(matches) == 1 else None

    def history(self, asset_id: int) -> list[AuditLogEntry]:
        """Return the audit trail of a visible asset, newest first."""
        self.get(asset_id)
        return entity_history(self._session, "asset", asset_id)

    # Commands -------------------------------------------------------------

    def create(self, data: AssetInput) -> Asset:
        """Create an asset after validating every field."""
        try:
            asset = self.prepare_create(data)
            self._session.flush()
            self.record_created(asset)
            self._session.commit()
        except IntegrityError:
            self._session.rollback()
            raise ValidationError(
                {"asset_tag": "Another asset already uses this tag."}
            ) from None
        return asset

    def update(
        self, asset_id: int, data: AssetInput, *, expected_version: int
    ) -> Asset:
        """Update an asset, rejecting the edit if someone else saved it first."""
        asset, changed = self.stage_update(
            asset_id, data, expected_version=expected_version
        )
        if not changed:
            return asset
        try:
            self._session.commit()
        except StaleDataError:
            self._session.rollback()
            raise ConflictError(
                "This asset was changed by someone else. Reload and try again."
            ) from None
        except IntegrityError:
            self._session.rollback()
            raise ValidationError(
                {"asset_tag": "Another asset already uses this tag."}
            ) from None
        return asset

    def prepare_create(self, data: AssetInput) -> Asset:
        """Validate a new asset and add it to the session without flushing.

        Lets a bulk import stage many assets and write them in one flush.
        After flushing, call ``record_created``; then the caller commits or
        rolls back. A tag taken concurrently raises ``IntegrityError`` on flush.
        """
        require(self._principal, Permission.ASSET_WRITE)
        values, custom = self._validate(data, current=None)
        asset = Asset(**values, custom_fields=custom)
        self._session.add(asset)
        return asset

    def record_created(self, asset: Asset) -> None:
        """Record the creation event of a flushed asset from ``prepare_create``."""
        changes = _snapshot(asset)
        if asset.intune_managed is False:
            changes.update(intune_values(asset))
        record_event(
            self._session,
            AssetCreated(
                entity_id=asset.id,
                actor_id=self._principal.id,
                changes=changes,
            ),
        )

    def stage_update(
        self, asset_id: int, data: AssetInput, *, expected_version: int | None
    ) -> tuple[Asset, bool]:
        """Validate and apply an edit plus its event without committing.

        Returns the asset and whether anything changed; an unchanged asset is
        left untouched. ``expected_version`` None skips the version check. The
        caller commits or rolls back.
        """
        require(self._principal, Permission.ASSET_WRITE)
        asset = self.get(asset_id)
        if expected_version is not None and asset.version != expected_version:
            raise ConflictError(
                "This asset was changed by someone else. Reload and try again."
            )
        values, custom = self._validate(data, current=asset)
        changes = diff(_snapshot(asset), _flatten(values, custom))
        if not changes:
            return asset, False
        for name, value in values.items():
            setattr(asset, name, value)
        asset.custom_fields = custom
        record_event(
            self._session,
            AssetUpdated(
                entity_id=asset.id, actor_id=self._principal.id, changes=changes
            ),
        )
        return asset, True

    def set_intune_management(
        self,
        asset_id: int,
        *,
        managed: bool,
        reason: str = "",
        note: str = "",
        expected_version: int | None,
    ) -> Asset:
        """Mark an asset as expected in Intune, or not managed by it (with a reason).

        Only these fields are validated, so an asset with an unrelated problem
        (say, a newly required metadata field) can still be marked.
        """
        asset, changed = self.stage_intune_management(
            asset_id,
            managed=managed,
            reason=reason,
            note=note,
            expected_version=expected_version,
        )
        if changed:
            try:
                self._session.commit()
            except StaleDataError:
                self._session.rollback()
                raise ConflictError(
                    "This asset was changed by someone else. Reload and try again."
                ) from None
        return asset

    def stage_intune_management(
        self,
        asset_id: int,
        *,
        managed: bool,
        reason: str = "",
        note: str = "",
        expected_version: int | None,
    ) -> tuple[Asset, bool]:
        """Validate and apply the Intune flag plus its event without committing."""
        require(self._principal, Permission.ASSET_WRITE)
        asset = self.get(asset_id)
        if expected_version is not None and asset.version != expected_version:
            raise ConflictError(
                "This asset was changed by someone else. Reload and try again."
            )
        values = validate_intune_management(managed, reason, note)
        changes = diff(intune_values(asset), values)
        if not changes:
            return asset, False
        asset.intune_managed = values["intune_managed"]
        asset.intune_exempt_reason = values["intune_exempt_reason"]
        asset.intune_exempt_note = values["intune_exempt_note"]
        record_event(
            self._session,
            AssetUpdated(
                entity_id=asset.id, actor_id=self._principal.id, changes=changes
            ),
        )
        return asset, True

    # Validation -----------------------------------------------------------

    def validate(self, data: AssetInput, *, current: Asset | None) -> None:
        """Raise ValidationError when ``data`` is not a valid asset; saves nothing.

        ``current`` is the asset being edited, or None for a new one.
        """
        self._validate(data, current=current)

    def _validate(
        self, data: AssetInput, *, current: Asset | None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Return validated core values and custom fields, or raise ValidationError."""
        errors: dict[str, str] = {}
        tag = normalize_asset_tag(data.asset_tag)
        if tag_error := validate_asset_tag(tag):
            errors["asset_tag"] = tag_error
        else:
            query = select(Asset.id).where(Asset.asset_tag == tag)
            if current is not None:
                query = query.where(Asset.id != current.id)
            if self._session.scalar(query) is not None:
                errors["asset_tag"] = "Another asset already uses this tag."
        try:
            status = AssetStatus(data.status)
        except ValueError:
            errors["status"] = "Pick a status."
            status = None

        self._check_reference(
            errors, "org_id", Org, data.org_id, current, required=True
        )
        self._check_reference(
            errors, "location_id", Location, data.location_id, current, required=True
        )
        self._check_reference(
            errors, "owner_id", User, data.owner_id, current, required=False
        )
        if "org_id" not in errors and "location_id" not in errors:
            location = self._session.get(Location, data.location_id)
            if location is not None and not location_fits_org(
                location.org_id, data.org_id
            ):
                errors["location_id"] = "Pick a location in this org, or a shared one."

        name = text_field(errors, "name", data.name, max_length=200)
        definitions = self._active_definitions()
        custom: dict[str, Any] = {}
        try:
            validated = validate_values(
                definitions,
                data.custom_fields,
                existing=current.custom_fields if current is not None else None,
                missing_booleans_false=not data.partial_custom_fields,
            )
        except MetadataValidationError as exc:
            errors.update(
                {f"{CUSTOM_FIELD_PREFIX}{k}": v for k, v in exc.errors.items()}
            )
        else:
            existing = current.custom_fields if current is not None else {}
            custom = merge_custom_fields(
                existing or {}, validated, (d.key for d in definitions)
            )

        if errors:
            raise ValidationError(errors)
        values = {
            "asset_tag": tag,
            "name": name,
            "status": status.value if status else "",
            "org_id": data.org_id,
            "location_id": data.location_id,
            "owner_id": data.owner_id,
        }
        return values, custom

    def _active_definitions(self) -> list[FieldDefinition]:
        """Return the fixed definitions, or read the active ones."""
        if self._definitions is not None:
            return self._definitions
        return self._fields.active_definitions()

    def _check_reference(
        self,
        errors: dict[str, str],
        attribute: str,
        model: type[Org] | type[Location] | type[User],
        value: int | None,
        current: Asset | None,
        *,
        required: bool,
    ) -> None:
        """Require an existing, active row; an unchanged inactive reference is kept."""
        if value is None:
            if required:
                errors[attribute] = "This field is required."
            return
        row = self._session.get(model, value)
        unchanged = current is not None and getattr(current, attribute) == value
        if row is None or (not row.active and not unchanged):
            errors[attribute] = "Pick an active option."

    def _visible(self, query):
        """Restrict ``query`` to assets the principal may see."""
        scope = asset_scope(self._principal)
        if scope.unrestricted:
            return query
        conditions = [Asset.owner_id == scope.owner_id]
        if scope.org_id is not None:
            conditions.append(Asset.org_id == scope.org_id)
        return query.where(or_(*conditions))
