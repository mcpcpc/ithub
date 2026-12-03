"""Installation location list maintenance (managers and administrators)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response

from ithub.auth.csrf import csrf_protect
from ithub.auth.dependencies import DbSession, require_permission
from ithub.domain.roles import Permission, Principal
from ithub.services.common import ValidationError
from ithub.services.locations import LocationService
from ithub.web.forms import FormData, RecordId, checkbox
from ithub.web.templating import flash, render

router = APIRouter(prefix="/locations", dependencies=[Depends(csrf_protect)])
LocationManager = Annotated[
    Principal, Depends(require_permission(Permission.LOCATION_MANAGE))
]

_FIELDS = ("name", "site", "building", "room")


@router.get("")
def list_locations(
    request: Request, db: DbSession, principal: LocationManager
) -> Response:
    """List every location, active first."""
    locations = LocationService(db, principal).list(include_inactive=True)
    return render(request, "locations/list.html", {"locations": locations})


@router.get("/new")
def new_location_page(request: Request, _principal: LocationManager) -> Response:
    """Show the add-location form."""
    return render(
        request, "locations/form.html", {"location": None, "values": {}, "errors": {}}
    )


@router.post("/new")
def create_location(
    request: Request, db: DbSession, principal: LocationManager, form: FormData
) -> Response:
    """Add a location."""
    try:
        location = LocationService(db, principal).create(
            **{f: form.get(f, "") for f in _FIELDS}
        )
    except ValidationError as exc:
        context = {"location": None, "values": form, "errors": exc.errors}
        return render(request, "locations/form.html", context, status_code=422)
    flash(request, f"Location {location.name} added.")
    return RedirectResponse("/locations", status_code=303)


@router.get("/{location_id}/edit")
def edit_location_page(
    request: Request, location_id: RecordId, db: DbSession, principal: LocationManager
) -> Response:
    """Show the edit form for a location."""
    location = LocationService(db, principal).get(location_id)
    values = {f: getattr(location, f) for f in _FIELDS}
    context = {"location": location, "values": values, "errors": {}}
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
        location = service.update(location_id, **{f: form.get(f, "") for f in _FIELDS})
    except ValidationError as exc:
        context = {
            "location": service.get(location_id),
            "values": form,
            "errors": exc.errors,
        }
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
