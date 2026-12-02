"""Errors and helpers shared by the application services."""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from ithub.domain.roles import Permission, Principal


class ServiceError(Exception):
    """Base class for errors the web layer turns into responses."""


class NotFoundError(ServiceError):
    """The record does not exist or the actor may not see it (rendered as 404)."""


class PermissionDeniedError(ServiceError):
    """The actor's role lacks the required permission (rendered as 403)."""


class ConflictError(ServiceError):
    """The record changed since it was loaded (rendered as 409)."""


class ValidationError(ServiceError):
    """Input failed validation; ``errors`` maps form field name to message."""

    def __init__(self, errors: Mapping[str, str]):
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))
        self.errors = dict(errors)


def require(principal: Principal, permission: Permission) -> None:
    """Raise PermissionDeniedError unless ``principal`` has ``permission``."""
    if not principal.can(permission):
        raise PermissionDeniedError(f"Missing permission {permission}.")


@dataclass(frozen=True)
class Page[T]:
    """One page of results plus the totals needed for pagination controls."""

    items: Sequence[T]
    total: int
    page: int
    per_page: int

    @property
    def pages(self) -> int:
        """Return the number of pages (at least 1)."""
        return max(1, math.ceil(self.total / self.per_page))

    @property
    def has_prev(self) -> bool:
        """Return True when there is a previous page."""
        return self.page > 1

    @property
    def has_next(self) -> bool:
        """Return True when there is a next page."""
        return self.page < self.pages


def paginate(
    session: Session, query: Select[Any], page: int, per_page: int
) -> Page[Any]:
    """Run ``query`` for one page and count the total matching rows."""
    page = max(1, page)
    total = session.scalar(
        select(func.count()).select_from(query.order_by(None).subquery())
    )
    items = (
        session.scalars(query.limit(per_page).offset((page - 1) * per_page))
        .unique()
        .all()
    )
    return Page(items=items, total=total or 0, page=page, per_page=per_page)


def clean(value: str | None, max_length: int) -> str:
    """Trim whitespace and enforce a maximum length on free-text input."""
    return (value or "").strip()[:max_length]


def diff(
    before: Mapping[str, Any], after: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """Return ``{field: {"from": old, "to": new}}`` for every changed key."""
    changes = {}
    for key in sorted(set(before) | set(after)):
        old, new = before.get(key), after.get(key)
        if old != new:
            changes[key] = {"from": old, "to": new}
    return changes
