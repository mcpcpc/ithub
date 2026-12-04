"""Roles, permissions, and the role-to-permission mapping (RBAC)."""

from dataclasses import dataclass
from enum import StrEnum


class Role(StrEnum):
    """The three roles a user account can hold."""

    ADMIN = "admin"
    MANAGER = "manager"
    USER = "user"

    @property
    def label(self) -> str:
        """Return the human-readable role name."""
        return _ROLE_LABELS[self]


_ROLE_LABELS = {
    Role.ADMIN: "Administrator",
    Role.MANAGER: "Manager (IT technician)",
    Role.USER: "User",
}


class Permission(StrEnum):
    """Discrete capabilities checked by services and routes."""

    ASSET_VIEW = "asset:view"
    ASSET_VIEW_ALL = "asset:view_all"
    ASSET_WRITE = "asset:write"
    ASSET_EXPORT = "asset:export"
    LOCATION_MANAGE = "location:manage"
    LOCATION_MANAGE_ALL = "location:manage_all"
    ORG_MANAGE = "org:manage"
    FIELD_MANAGE = "field:manage"
    REQUEST_SUBMIT = "request:submit"
    REQUEST_MANAGE = "request:manage"
    USER_MANAGE = "user:manage"
    AUDIT_VIEW = "audit:view"


_USER_PERMISSIONS = frozenset({Permission.ASSET_VIEW, Permission.REQUEST_SUBMIT})

_MANAGER_PERMISSIONS = _USER_PERMISSIONS | {
    Permission.ASSET_VIEW_ALL,
    Permission.ASSET_WRITE,
    Permission.ASSET_EXPORT,
    Permission.LOCATION_MANAGE,
    Permission.REQUEST_MANAGE,
    Permission.AUDIT_VIEW,
}

_ADMIN_PERMISSIONS = _MANAGER_PERMISSIONS | {
    Permission.LOCATION_MANAGE_ALL,
    Permission.ORG_MANAGE,
    Permission.FIELD_MANAGE,
    Permission.USER_MANAGE,
}

ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.USER: _USER_PERMISSIONS,
    Role.MANAGER: frozenset(_MANAGER_PERMISSIONS),
    Role.ADMIN: frozenset(_ADMIN_PERMISSIONS),
}


def has_permission(role: Role | str, permission: Permission) -> bool:
    """Return True when ``role`` grants ``permission``; unknown roles grant nothing."""
    try:
        resolved = Role(role)
    except ValueError:
        return False
    return permission in ROLE_PERMISSIONS[resolved]


@dataclass(frozen=True)
class Principal:
    """The authenticated actor performing an operation."""

    id: int
    role: Role
    org_id: int | None = None

    def can(self, permission: Permission) -> bool:
        """Return True when this principal's role grants ``permission``."""
        return has_permission(self.role, permission)
