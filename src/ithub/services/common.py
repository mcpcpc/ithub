"""Errors and helpers shared by the application services."""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import InstrumentedAttribute, Session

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

    @property
    def first_index(self) -> int:
        """Return the 1-based position of the first item on this page (0 if empty)."""
        return (self.page - 1) * self.per_page + 1 if self.items else 0

    @property
    def last_index(self) -> int:
        """Return the 1-based position of the last item on this page."""
        return (self.page - 1) * self.per_page + len(self.items)


def paginate(
    session: Session, query: Select[Any], page: int, per_page: int
) -> Page[Any]:
    """Run ``query`` for one page, clamping ``page`` into the valid range."""
    total = (
        session.scalar(
            select(func.count()).select_from(query.order_by(None).subquery())
        )
        or 0
    )
    pages = max(1, math.ceil(total / per_page))
    page = min(max(1, page), pages)
    items = (
        session.scalars(query.limit(per_page).offset((page - 1) * per_page))
        .unique()
        .all()
    )
    return Page(items=items, total=total, page=page, per_page=per_page)


def clean(value: str | None) -> str:
    """Trim surrounding whitespace from free-text input."""
    return (value or "").strip()


def text_field(
    errors: dict[str, str],
    field: str,
    raw: str | None,
    *,
    max_length: int,
    required: bool = False,
    required_message: str = "This field is required.",
) -> str:
    """Trim ``raw`` and record a required or too-long error; never truncates."""
    value = clean(raw)
    if required and not value:
        errors[field] = required_message
    elif len(value) > max_length:
        errors[field] = f"Keep this under {max_length} characters."
    return value


def is_taken(
    session: Session,
    column: InstrumentedAttribute,
    value: str,
    *,
    exclude_id: int | None = None,
) -> bool:
    """Return True when another row already uses ``value``, ignoring case."""
    model = column.class_
    query = select(model.id).where(func.casefold(column) == value.casefold())
    if exclude_id is not None:
        query = query.where(model.id != exclude_id)
    return session.scalar(query.limit(1)) is not None


def flush_or_invalid(session: Session, errors: Mapping[str, str]) -> None:
    """Flush; a unique-constraint race becomes a ValidationError, not a 500."""
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        raise ValidationError(errors) from None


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
