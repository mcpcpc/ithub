"""Installation location list maintenance (managers and administrators)."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response

from ithub.auth.csrf import csrf_protect
from ithub.auth.dependencies import DbSession, require_permission
from ithub.db.models import Location, Org
from ithub.domain.roles import Permission, Principal
from ithub.services.common import PermissionDeniedError, ValidationError
from ithub.services.locations import LocationService
from ithub.web.forms import FormData, RecordId, checkbox, optional_int
from ithub.web.templating import flash, render

router = APIRouter(prefix="/locations", dependencies=[Depends(csrf_protect)])
LocationManager = Annotated[
    Principal, Depends(require_permission(Permission.LOCATION_MANAGE))
]

_TEXT_FIELDS = ("name", "site", "building", "room")


def _submitted(form: dict[str, str]) -> dict[str, Any]:
    values: dict[str, Any] = {f: form.get(f, "") for f in _TEXT_FIELDS}
    values["org_id"] = optional_int(form.get("org_id"))
    return values


def _group_by_org(locations: list[Location]) -> list[tuple[Org | None, list[Location]]]:
    """Group locations under their org, orgs by name, shared ones last."""
    groups: dict[int | None, list[Location]] = {}
    for location in locations:
        groups.setdefault(location.org_id, []).append(location)
    owned = sorted(
        ((rows[0].org, rows) for key, rows in groups.items() if key is not None),
        key=lambda group: group[0].name.casefold(),
    )
    return [*owned, *([(None, groups[None])] if None in groups else [])]


def _form_context(
    service: LocationService,
    principal: Principal,
    *,
    location: Location | None,
    values: dict[str, Any],
    errors: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "location": location,
        "values": values,
        "errors": errors or {},
        "orgs": service.assignable_orgs(location),
        "can_share": principal.can(Permission.LOCATION_MANAGE_ALL),
    }


@router.get("")
def list_locations(
    request: Request, db: DbSession, principal: LocationManager
) -> Response:
    """List the locations this principal maintains, plus shared ones."""
    service = LocationService(db, principal)
    locations = service.maintained()
    context = {
        "groups": _group_by_org(locations),
        "editable": {loc.id for loc in locations if service.can_manage(loc.org_id)},
        "can_add": service.can_add(),
        "can_share": principal.can(Permission.LOCATION_MANAGE_ALL),
    }
    return render(request, "locations/list.html", context)


@router.get("/new")
def new_location_page(
    request: Request, db: DbSession, principal: LocationManager
) -> Response:
    """Show the add-location form."""
    service = LocationService(db, principal)
    if not service.can_add():
        raise PermissionDeniedError("Only managers with an org can add locations.")
    values = {"org_id": principal.org_id or ""}
    context = _form_context(service, principal, location=None, values=values)
    return render(request, "locations/form.html", context)


@router.post("/new")
def create_location(
    request: Request, db: DbSession, principal: LocationManager, form: FormData
) -> Response:
    """Add a location."""
    service = LocationService(db, principal)
    try:
        location = service.create(**_submitted(form))
    except ValidationError as exc:
        context = _form_context(
            service, principal, location=None, values=form, errors=exc.errors
        )
        return render(request, "locations/form.html", context, status_code=422)
    flash(request, f"Location {location.name} added.")
    return RedirectResponse("/locations", status_code=303)


@router.get("/{location_id}/edit")
def edit_location_page(
    request: Request, location_id: RecordId, db: DbSession, principal: LocationManager
) -> Response:
    """Show the edit form for a location."""
    service = LocationService(db, principal)
    location = service.get_editable(location_id)
    values = {f: getattr(location, f) for f in _TEXT_FIELDS}
    values["org_id"] = location.org_id or ""
    context = _form_context(service, principal, location=location, values=values)
    return render(request, "locations/form.html", context)


@router.post("/{location_id}/edit")
def update_location(
    request: Request,
    location_id: RecordId,
    db: DbSession,
    principal: LocationManager,
    form: FormData,
) -> Response:
    """Save location changes."""
    service = LocationService(db, principal)
    try:
        location = service.update(location_id, **_submitted(form))
    except ValidationError as exc:
        context = _form_context(
            service,
            principal,
            location=service.get(location_id),
            values=form,
            errors=exc.errors,
        )
        return render(request, "locations/form.html", context, status_code=422)
    flash(request, f"Location {location.name} saved.")
    return RedirectResponse("/locations", status_code=303)


@router.post("/{location_id}/active")
def set_location_active(
    request: Request,
    location_id: RecordId,
    db: DbSession,
    principal: LocationManager,
    form: FormData,
) -> Response:
    """Deactivate or reactivate a location."""
    location = LocationService(db, principal).set_active(
        location_id, checkbox(form, "active")
    )
    state = "reactivated" if location.active else "deactivated"
    flash(request, f"Location {location.name} {state}.")
    return RedirectResponse("/locations", status_code=303)
