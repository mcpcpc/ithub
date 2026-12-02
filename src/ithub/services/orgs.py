"""Org management (administrators only)."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from ithub.db.models import Org
from ithub.domain.events import OrgCreated, OrgUpdated
from ithub.domain.roles import Permission, Principal
from ithub.events.outbox import record_event
from ithub.services.common import NotFoundError, ValidationError, clean, diff, require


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

    def create(self, *, name: str, code: str) -> Org:
        """Create an org with a unique name and code."""
        require(self._principal, Permission.ORG_MANAGE)
        name, code = clean(name, 120), clean(code, 20).upper()
        self._validate(name, code, org_id=None)
        org = Org(name=name, code=code)
        self._session.add(org)
        self._session.flush()
        record_event(
            self._session,
            OrgCreated(
                entity_id=org.id,
                actor_id=self._principal.id,
                changes={"name": name, "code": code},
            ),
        )
        self._session.commit()
        return org

    def update(self, org_id: int, *, name: str, code: str) -> Org:
        """Rename or recode an org."""
        require(self._principal, Permission.ORG_MANAGE)
        org = self.get(org_id)
        name, code = clean(name, 120), clean(code, 20).upper()
        self._validate(name, code, org_id=org.id)
        changes = diff(
            {"name": org.name, "code": org.code}, {"name": name, "code": code}
        )
        if changes:
            org.name, org.code = name, code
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

    def _validate(self, name: str, code: str, *, org_id: int | None) -> None:
        errors = {}
        if not name:
            errors["name"] = "Name is required."
        elif self._taken(Org.name, name, org_id):
            errors["name"] = "Another org already uses this name."
        if not code:
            errors["code"] = "Code is required."
        elif self._taken(Org.code, code, org_id):
            errors["code"] = "Another org already uses this code."
        if errors:
            raise ValidationError(errors)

    def _taken(self, column, value: str, org_id: int | None) -> bool:
        query = select(Org.id).where(column == value)
        if org_id is not None:
            query = query.where(Org.id != org_id)
        return self._session.scalar(query) is not None
