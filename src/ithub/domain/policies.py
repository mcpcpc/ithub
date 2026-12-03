"""Record-level visibility rules layered on top of role permissions."""

from dataclasses import dataclass

from ithub.domain.roles import Permission, Principal


@dataclass(frozen=True)
class AssetScope:
    """Describes which assets a principal may see.

    When ``unrestricted`` is False, an asset is visible if it belongs to
    ``org_id`` or is owned by ``owner_id``.
    """

    unrestricted: bool
    org_id: int | None = None
    owner_id: int | None = None


def asset_scope(principal: Principal) -> AssetScope:
    """Return the asset visibility scope for ``principal``."""
    if principal.can(Permission.ASSET_VIEW_ALL):
        return AssetScope(unrestricted=True)
    return AssetScope(
        unrestricted=False, org_id=principal.org_id, owner_id=principal.id
    )


def can_view_asset(principal: Principal, *, org_id: int, owner_id: int | None) -> bool:
    """Return True when ``principal`` may see an asset with this org and owner."""
    if not principal.can(Permission.ASSET_VIEW):
        return False
    scope = asset_scope(principal)
    if scope.unrestricted:
        return True
    in_org = scope.org_id is not None and org_id == scope.org_id
    return in_org or owner_id == scope.owner_id


def can_view_request(principal: Principal, *, requester_id: int) -> bool:
    """Return True when ``principal`` may see a request raised by ``requester_id``."""
    return principal.can(Permission.REQUEST_MANAGE) or principal.id == requester_id


def location_fits_org(location_org_id: int | None, org_id: int | None) -> bool:
    """Return True when a location may hold an asset of ``org_id``.

    A shared location (no org) fits every org; an org's own location fits only
    that org.
    """
    return location_org_id is None or location_org_id == org_id


def can_manage_location(principal: Principal, location_org_id: int | None) -> bool:
    """Return True when ``principal`` may add or change a location in this org.

    Administrators manage every location, shared ones included. Managers manage
    only the locations of their own org.
    """
    if not principal.can(Permission.LOCATION_MANAGE):
        return False
    if principal.can(Permission.LOCATION_MANAGE_ALL):
        return True
    return location_org_id is not None and location_org_id == principal.org_id
