"""Connectivity map: every active asset by org and location, with its check-in."""

from collections.abc import Mapping

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response

from ithub.auth.csrf import csrf_protect
from ithub.auth.dependencies import AppSettings, CurrentPrincipal, DbSession
from ithub.domain.connectivity import (
    SEVERITY,
    ConnectivityState,
    DeviceInventoryError,
    MapFilter,
)
from ithub.domain.roles import Principal
from ithub.services.connectivity import (
    ConnectivityNotConfiguredError,
    ConnectivityService,
)
from ithub.web.forms import FormData, optional_int
from ithub.web.templating import render

router = APIRouter(prefix="/assets/connectivity", dependencies=[Depends(csrf_protect)])

PAGE_PATH = "/assets/connectivity"
WRONG_ORG = "wrong_org"


def _view(params: Mapping[str, str]) -> MapFilter:
    """Return the filters in ``params``, ignoring anything unknown."""
    state_value = params.get("state") or ""
    try:
        state = ConnectivityState(state_value) if state_value else None
    except ValueError:
        state = None
    return MapFilter(
        state=state,
        wrong_org_only=state_value == WRONG_ORG,
        org_id=optional_int(params.get("org")),
    )


def _query(view: MapFilter) -> str:
    """Return the query string that reproduces ``view``."""
    parts = []
    if view.state:
        parts.append(f"state={view.state.value}")
    elif view.wrong_org_only:
        parts.append(f"state={WRONG_ORG}")
    if view.org_id is not None:
        parts.append(f"org={view.org_id}")
    return "?" + "&".join(parts) if parts else ""


def _service(
    request: Request, db: DbSession, principal: Principal, settings: AppSettings
) -> ConnectivityService:
    state = request.app.state
    return ConnectivityService(
        db,
        principal,
        state.device_source,
        thresholds=state.connectivity_thresholds,
        device_id_field=settings.intune_device_id_field,
    )


@router.get("")
def connectivity_map(
    request: Request, db: DbSession, principal: CurrentPrincipal, settings: AppSettings
) -> Response:
    """Show assets by org and location, the ones that stopped checking in first."""
    view = _view(request.query_params)
    service = _service(request, db, principal, settings)
    context = {
        "view": view,
        "states": SEVERITY,
        "wrong_org_value": WRONG_ORG,
        "thresholds": request.app.state.connectivity_thresholds,
        "report": None,
        "not_configured": False,
        "error": "",
        "device_id_field": settings.intune_device_id_field.strip(),
    }
    try:
        context["report"] = service.report(view)
    except ConnectivityNotConfiguredError:
        context["not_configured"] = True
    except DeviceInventoryError as exc:
        context["error"] = str(exc)
    return render(request, "assets/connectivity.html", context)


@router.post("/refresh")
def refresh_connectivity(
    request: Request,
    form: FormData,
    db: DbSession,
    principal: CurrentPrincipal,
    settings: AppSettings,
) -> Response:
    """Read devices from Intune again (at most once a minute), then show the map."""
    service = _service(request, db, principal, settings)
    try:
        service.refresh()
    except (ConnectivityNotConfiguredError, DeviceInventoryError):
        pass  # the page explains what's wrong
    return RedirectResponse(PAGE_PATH + _query(_view(form)), status_code=303)
