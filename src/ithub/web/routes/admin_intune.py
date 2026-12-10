"""Admin → Intune: connection status, group-to-org mapping and sync runs."""

from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from ithub.auth.csrf import csrf_protect
from ithub.auth.dependencies import DbSession, require_permission
from ithub.config import Settings
from ithub.domain.roles import Permission, Principal
from ithub.integrations.graph import GroupInfo
from ithub.services.common import ValidationError
from ithub.services.intune import IntuneGroupService, SyncTrigger, recent_runs
from ithub.services.orgs import OrgService
from ithub.timeutil import utcnow
from ithub.web.forms import FormData, RecordId, checkbox, optional_int
from ithub.web.routes.fleet import start_sync, sync_status
from ithub.web.templating import flash, render

router = APIRouter(prefix="/admin/intune", dependencies=[Depends(csrf_protect)])
IntuneAdmin = Annotated[Principal, Depends(require_permission(Permission.ORG_MANAGE))]

GROUP_LABELS = {"org_id": "Org", "object_id": "Group object ID", "label": "Label"}


def _context(
    request: Request,
    db: Session,
    principal: Principal,
    *,
    values: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
    checked: GroupInfo | None = None,
) -> dict[str, Any]:
    settings: Settings = request.app.state.settings
    expires = settings.graph_secret_expires
    return {
        "configured": request.app.state.intune_sync is not None,
        "settings": settings,
        "groups": IntuneGroupService(db, principal).list(),
        "org_options": [
            (org.id, org.name) for org in OrgService(db, principal).list() if org.active
        ],
        "runs": recent_runs(db),
        "status": sync_status(db, settings),
        "secret_days_left": (
            (expires - utcnow().date()).days if expires is not None else None
        ),
        "values": values or {},
        "errors": errors or {},
        "checked": checked,
        "labels": GROUP_LABELS,
    }


@router.get("")
def intune_page(request: Request, db: DbSession, principal: IntuneAdmin) -> Response:
    """Show the connection, the groups and recent syncs."""
    return render(request, "admin/intune.html", _context(request, db, principal))


@router.post("/groups")
def add_group(
    request: Request, db: DbSession, principal: IntuneAdmin, form: FormData
) -> Response:
    """Check a group with Graph (``mode=check``) or add it to an org."""
    factory = request.app.state.graph_client_factory
    if factory is None:
        flash(request, "Connect Intune first: set the app credentials.", "error")
        return RedirectResponse("/admin/intune", status_code=303)
    service = IntuneGroupService(db, principal)
    arguments = {
        "org_id": optional_int(form.get("org_id")),
        "object_id": form.get("object_id", ""),
        "label": form.get("label", ""),
        "client": factory(),
    }
    try:
        if form.get("mode") == "check":
            info = service.check(**arguments)
            values = {**form, "label": form.get("label") or info.display_name}
            context = _context(request, db, principal, values=values, checked=info)
            return render(request, "admin/intune.html", context)
        group = service.add(**arguments)
    except ValidationError as exc:
        context = _context(request, db, principal, values=form, errors=exc.errors)
        return render(request, "admin/intune.html", context, status_code=422)
    flash(
        request,
        f"Added {group.label} to {group.org.name}. Its devices appear after the "
        "next sync; use Sync now to fetch them straight away.",
    )
    return RedirectResponse("/admin/intune", status_code=303)


@router.post("/groups/{group_id}/active")
def set_group_active(
    request: Request,
    group_id: RecordId,
    db: DbSession,
    principal: IntuneAdmin,
    form: FormData,
) -> Response:
    """Stop syncing a group, or start again."""
    group = IntuneGroupService(db, principal).set_active(
        group_id, checkbox(form, "active")
    )
    flash(request, f"{group.label} {'reactivated' if group.active else 'deactivated'}.")
    return RedirectResponse("/admin/intune", status_code=303)


@router.post("/sync")
def sync_now(
    request: Request,
    background: BackgroundTasks,
    db: DbSession,
    principal: IntuneAdmin,
) -> Response:
    """Sync every group now (the cooldown applies, the daily budget doesn't)."""
    start_sync(
        request,
        background,
        db,
        principal,
        org_id=None,
        trigger=SyncTrigger.ADMIN,
        enforce_budget=False,
    )
    return RedirectResponse("/admin/intune", status_code=303)
