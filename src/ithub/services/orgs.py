"""Org management (administrators only)."""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from ithub.db.models import Org, OrgIntuneGroup
from ithub.domain.connectivity import parse_group_ids
from ithub.domain.events import OrgCreated, OrgUpdated
from ithub.domain.roles import Permission, Principal
from ithub.events.outbox import record_event
from ithub.services.common import (
    NotFoundError,
    ValidationError,
    diff,
    flush_or_invalid,
    is_taken,
    require,
    text_field,
)

_CODE_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9_-]*$")
_TAKEN = {"name": "Another org already uses this name."}


class OrgService:
    """Create, edit, deactivate and list orgs."""

    def __init__(self, session: Session, principal: Principal) -> None:
        self._session = session
        self._principal = principal

    def list(self, *, include_inactive: bool = False) -> list[Org]:
        """Return orgs ordered by name; any signed-in user may list them."""
        query = select(Org).order_by(Org.name)
        if not include_inactive:
            query = query.where(Org.active.is_(True))
        return list(self._session.scalars(query))

    def get(self, org_id: int) -> Org:
        """Return one org or raise NotFoundError."""
        org = self._session.get(Org, org_id)
        if org is None:
            raise NotFoundError("Org not found.")
        return org

    def create(self, *, name: str, code: str, intune_groups: str = "") -> Org:
        """Create an org with a unique name and code (case-insensitive).

        ``intune_groups`` is pasted text holding the org's Entra group IDs.
        """
        require(self._principal, Permission.ORG_MANAGE)
        name, code, groups = self._validate(name, code, intune_groups, org_id=None)
        org = Org(name=name, code=code)
        org.intune_groups = [OrgIntuneGroup(group_id=g) for g in groups]
        self._session.add(org)
        flush_or_invalid(self._session, _TAKEN)
        changes: dict[str, object] = {"name": name, "code": code}
        if groups:
            changes["intune_groups"] = sorted(groups)
        record_event(
            self._session,
            OrgCreated(entity_id=org.id, actor_id=self._principal.id, changes=changes),
        )
        self._session.commit()
        return org

    def update(
        self,
        org_id: int,
        *,
        name: str,
        code: str,
        intune_groups: str | None = None,
    ) -> Org:
        """Rename or recode an org, and replace its Intune groups unless None."""
        require(self._principal, Permission.ORG_MANAGE)
        org = self.get(org_id)
        current = sorted(g.group_id for g in org.intune_groups)
        name, code, groups = self._validate(
            name,
            code,
            " ".join(current) if intune_groups is None else intune_groups,
            org_id=org.id,
        )
        changes = diff(
            {"name": org.name, "code": org.code, "intune_groups": current},
            {"name": name, "code": code, "intune_groups": sorted(groups)},
        )
        if changes:
            org.name, org.code = name, code
            # Keep unchanged rows: deleting and re-adding the same ID in one
            # flush would trip the unique constraint.
            org.intune_groups = [
                g for g in org.intune_groups if g.group_id in groups
            ] + [OrgIntuneGroup(group_id=g) for g in groups if g not in current]
            flush_or_invalid(self._session, _TAKEN)
            record_event(
                self._session,
                OrgUpdated(
                    entity_id=org.id, actor_id=self._principal.id, changes=changes
                ),
            )
            self._session.commit()
        return org

    def set_active(self, org_id: int, active: bool) -> Org:
        """Deactivate or reactivate an org; inactive orgs cannot receive new assets."""
        require(self._principal, Permission.ORG_MANAGE)
        org = self.get(org_id)
        if org.active != active:
            changes = diff({"active": org.active}, {"active": active})
            org.active = active
            record_event(
                self._session,
                OrgUpdated(
                    entity_id=org.id, actor_id=self._principal.id, changes=changes
                ),
            )
            self._session.commit()
        return org

    def group_ids(self, org: Org) -> list[str]:
        """Return the org's Intune group IDs, sorted."""
        return sorted(g.group_id for g in org.intune_groups)

    def _validate(
        self, name: str, code: str, intune_groups: str, *, org_id: int | None
    ) -> tuple[str, str, list[str]]:
        errors: dict[str, str] = {}
        name = text_field(
            errors,
            "name",
            name,
            max_length=120,
            required=True,
            required_message="Name is required.",
        )
        code = text_field(
            errors,
            "code",
            code,
            max_length=20,
            required=True,
            required_message="Code is required.",
        ).upper()
        if "name" not in errors and is_taken(
            self._session, Org.name, name, exclude_id=org_id
        ):
            errors["name"] = _TAKEN["name"]
        if "code" not in errors:
            if not _CODE_PATTERN.match(code):
                errors["code"] = (
                    "Use letters, digits, dashes or underscores, no spaces."
                )
            elif is_taken(self._session, Org.code, code, exclude_id=org_id):
                errors["code"] = "Another org already uses this code."
        groups, group_error = parse_group_ids(intune_groups)
        if group_error:
            errors["intune_groups"] = group_error
        elif groups:
            taken = self._session.execute(
                select(OrgIntuneGroup.group_id, Org.name)
                .join(Org, Org.id == OrgIntuneGroup.org_id)
                .where(OrgIntuneGroup.group_id.in_(groups))
                .where(OrgIntuneGroup.org_id != (org_id or 0))
            ).first()
            if taken is not None:
                errors["intune_groups"] = (
                    f"Group {taken.group_id} already belongs to {taken.name}. "
                    "A group can belong to one org only."
                )
        if errors:
            raise ValidationError(errors)
        return name, code, groups
