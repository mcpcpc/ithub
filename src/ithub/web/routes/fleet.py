"""The Fleet page: fleet health and Intune reconciliation for IT staff."""

from datetime import timedelta
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ithub.auth.csrf import csrf_protect
from ithub.auth.dependencies import AppSettings, CurrentPrincipal, DbSession
from ithub.config import Settings
from ithub.db.models import IntuneGroup, Org
from ithub.domain.intune import DeviceHealth, MatchMethod
from ithub.domain.roles import Permission, Principal
from ithub.services.common import ValidationError, require
from ithub.services.fleet import (
    FleetService,
    FleetView,
    MismatchReason,
    MissingReason,
    paginate_rows,
    segments,
)
from ithub.services.intune import (
    IntuneLinkService,
    SyncTrigger,
    is_sync_running,
    last_success,
    refresh_available_at,
    requests_since,
)
from ithub.timeutil import utcnow
from ithub.web.forms import FormData, RecordId, optional_int, page_number
from ithub.web.templating import flash, is_htmx, render

router = APIRouter(prefix="/fleet", dependencies=[Depends(csrf_protect)])

MISSING_REASONS = {
    MissingReason.LEFT_GROUPS.value: "Left its Intune groups",
    MissingReason.OTHER_ORG.value: "Found in another org's group",
    MissingReason.NOT_FOUND.value: "Serial not found in Intune",
}
MISMATCH_REASONS = {
    MismatchReason.RETIRED.value: "Retired in ITHub, still in Intune",
    MismatchReason.IN_STOCK.value: "In stock in ITHub, but enrolled",
    MismatchReason.NOT_MANAGED.value: "Marked not managed, but enrolled",
    MismatchReason.OTHER_ORG.value: "Asset belongs to another org",
}


def fleet_service(
    db: Session, principal: Principal, settings: Settings
) -> FleetService:
    """Build the read service with the configured thresholds."""
    return FleetService(
        db,
        principal,
        stale_days=settings.intune_stale_days,
    )


def sync_status(
    db: Session, settings: Settings, *, org_id: int | None = None
) -> dict[str, Any]:
    """Return what the page needs to say about freshness, refresh and budget."""
    now = utcnow()
    last = last_success(db)
    available_at = refresh_available_at(
        db,
        org_id=org_id,
        cooldown=timedelta(minutes=settings.intune_refresh_cooldown_minutes),
        now=now,
    )
    used = requests_since(db, now - timedelta(days=1))
    return {
        "last_sync": last,
        "next_sync": (
            last.started_at + timedelta(hours=settings.intune_sync_interval_hours)
            if last is not None and settings.intune_sync_enabled
            else None
        ),
        "running": is_sync_running(db, now),
        "refresh_available_at": available_at,
        "requests_today": used,
        "budget": settings.intune_daily_request_budget,
        "over_budget": used >= settings.intune_daily_request_budget,
    }


def start_sync(
    request: Request,
    background: BackgroundTasks,
    db: Session,
    principal: Principal,
    *,
    org_id: int | None,
    trigger: str,
    enforce_budget: bool = True,
) -> None:
    """Queue a sync after the response, or flash why it can't run now."""
    sync = request.app.state.intune_sync
    settings: Settings = request.app.state.settings
    if sync is None:
        flash(request, "Intune isn't connected yet.", "error")
        return
    status = sync_status(db, settings, org_id=org_id)
    if status["running"]:
        flash(request, "A sync is already running. It'll finish in a minute or two.")
        return
    if status["refresh_available_at"] is not None:
        flash(
            request,
            "Intune was synced a few minutes ago. You can refresh again at "
            f"{status['refresh_available_at']:%H:%M} UTC.",
            "error",
        )
        return
    if enforce_budget and status["over_budget"]:
        flash(
            request,
            "Today's Graph request budget is used up. Scheduled syncs still run.",
            "error",
        )
        return
    background.add_task(sync.run, trigger=trigger, org_id=org_id, actor_id=principal.id)
    flash(request, "Refresh started. Reload in a minute to see the new numbers.")


def _views(snapshot) -> list[dict[str, Any]]:
    return [
        {
            "view": view,
            "count": None if view is FleetView.OVERVIEW else snapshot.count(view),
        }
        for view in FleetView
    ]


@router.get("")
def fleet_page(
    request: Request, db: DbSession, principal: CurrentPrincipal, settings: AppSettings
) -> Response:
    """Overview tiles and reconciliation, or one worklist tab (``?view=``)."""
    service = fleet_service(db, principal, settings)
    params = request.query_params
    try:
        view = FleetView(params.get("view") or FleetView.OVERVIEW)
    except ValueError:
        view = FleetView.OVERVIEW
    org_id = optional_int(params.get("org_id"))
    q = params.get("q", "")[:100] if view is not FleetView.OVERVIEW else ""
    snapshot = service.snapshot(org_id, q)
    rows = snapshot.lists.get(view, [])
    context = {
        "view": view,
        "views": _views(service.snapshot(org_id) if q else snapshot),
        "snapshot": snapshot,
        "segments": segments(snapshot.totals),
        "org_segments": {row.org.id: segments(row.counts) for row in snapshot.orgs},
        "page": paginate_rows(
            rows, page_number(params.get("page")), settings.page_size
        ),
        "org_id": org_id,
        "q": q,
        "orgs": _org_choices(db),
        "has_groups": service.has_groups(),
        "configured": request.app.state.intune_sync is not None,
        "status": sync_status(db, settings, org_id=org_id),
        "stale_days": settings.intune_stale_days,
        "MISSING_REASONS": MISSING_REASONS,
        "MISMATCH_REASONS": MISMATCH_REASONS,
        "FleetView": FleetView,
        "DeviceHealth": DeviceHealth,
    }
    if is_htmx(request) and request.headers.get("hx-target") == "fleet-results":
        return render(request, "fleet/_results.html", context)
    return render(request, "fleet/index.html", context)


def _org_choices(db: Session) -> list[Org]:
    """Orgs that have Intune groups, for the scope filter."""
    return list(
        db.scalars(
            select(Org).where(Org.id.in_(select(IntuneGroup.org_id))).order_by(Org.name)
        )
    )


@router.post("/refresh")
def refresh(
    request: Request,
    background: BackgroundTasks,
    db: DbSession,
    principal: CurrentPrincipal,
    form: FormData,
) -> Response:
    """Re-sync one org's groups (or all of them) in the background."""
    require(principal, Permission.ASSET_WRITE)
    org_id = optional_int(form.get("org_id"))
    start_sync(
        request, background, db, principal, org_id=org_id, trigger=SyncTrigger.REFRESH
    )
    target = f"/fleet?org_id={org_id}" if org_id else "/fleet"
    return RedirectResponse(target, status_code=303)


def _device_context(
    db: Session,
    principal: Principal,
    settings: Settings,
    device_id: int,
    *,
    values: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
) -> dict[str, Any]:
    device = IntuneLinkService(db, principal).device(device_id)
    link = device.link
    return {
        "device": device,
        "groups": sorted(
            (m.group for m in device.memberships), key=lambda g: g.label.casefold()
        ),
        "health": fleet_service(db, principal, settings).health(device),
        "asset": link.asset if link else None,
        "matched_by": MatchMethod(link.matched_by) if link else None,
        "stale_days": settings.intune_stale_days,
        "values": values or {},
        "errors": errors or {},
    }


@router.get("/devices/{device_id}")
def device_page(
    request: Request,
    device_id: RecordId,
    db: DbSession,
    principal: CurrentPrincipal,
    settings: AppSettings,
) -> Response:
    """One device as Intune reports it, and the asset it's linked to."""
    context = _device_context(db, principal, settings, device_id)
    return render(request, "fleet/device.html", context)


@router.post("/devices/{device_id}/link")
def link_device(
    request: Request,
    device_id: RecordId,
    db: DbSession,
    principal: CurrentPrincipal,
    settings: AppSettings,
    form: FormData,
) -> Response:
    """Link the device to an asset by its tag."""
    try:
        link = IntuneLinkService(db, principal).link(
            device_id, form.get("asset_tag", "")
        )
    except ValidationError as exc:
        db.rollback()
        context = _device_context(
            db, principal, settings, device_id, values=form, errors=exc.errors
        )
        return render(request, "fleet/device.html", context, status_code=422)
    flash(request, f"Linked to {link.asset.asset_tag}.")
    return RedirectResponse(f"/fleet/devices/{device_id}", status_code=303)


@router.post("/devices/{device_id}/unlink")
def unlink_device(
    request: Request, device_id: RecordId, db: DbSession, principal: CurrentPrincipal
) -> Response:
    """Remove the device's link; serial matching won't re-create it."""
    IntuneLinkService(db, principal).unlink(device_id)
    flash(request, "Unlinked. ITHub won't link this device by serial number again.")
    return RedirectResponse(f"/fleet/devices/{device_id}", status_code=303)
