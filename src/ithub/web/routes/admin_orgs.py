"""Org management pages (administrators only)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response

from ithub.auth.csrf import csrf_protect
from ithub.auth.dependencies import DbSession, require_permission
from ithub.domain.roles import Permission, Principal
from ithub.services.common import ValidationError
from ithub.services.orgs import OrgService
from ithub.web.forms import FormData, RecordId, checkbox
from ithub.web.templating import flash, render

router = APIRouter(prefix="/admin/orgs", dependencies=[Depends(csrf_protect)])
OrgAdmin = Annotated[Principal, Depends(require_permission(Permission.ORG_MANAGE))]


@router.get("")
def list_orgs(request: Request, db: DbSession, principal: OrgAdmin) -> Response:
    """List every org."""
    orgs = OrgService(db, principal).list(include_inactive=True)
    return render(request, "admin/orgs.html", {"orgs": orgs})


@router.get("/new")
def new_org_page(request: Request, _principal: OrgAdmin) -> Response:
    """Show the create-org form."""
    return render(
        request, "admin/org_form.html", {"org": None, "values": {}, "errors": {}}
    )


@router.post("/new")
def create_org(
    request: Request, db: DbSession, principal: OrgAdmin, form: FormData
) -> Response:
    """Create an org."""
    try:
        org = OrgService(db, principal).create(
            name=form.get("name", ""),
            code=form.get("code", ""),
            intune_groups=form.get("intune_groups", ""),
        )
    except ValidationError as exc:
        context = {"org": None, "values": form, "errors": exc.errors}
        return render(request, "admin/org_form.html", context, status_code=422)
    flash(request, f"Org {org.name} created.")
    return RedirectResponse("/admin/orgs", status_code=303)


@router.get("/{org_id}/edit")
def edit_org_page(
    request: Request, org_id: RecordId, db: DbSession, principal: OrgAdmin
) -> Response:
    """Show the edit form for an org."""
    service = OrgService(db, principal)
    org = service.get(org_id)
    values = {
        "name": org.name,
        "code": org.code,
        "intune_groups": "\n".join(service.group_ids(org)),
    }
    return render(
        request, "admin/org_form.html", {"org": org, "values": values, "errors": {}}
    )


@router.post("/{org_id}/edit")
def update_org(
    request: Request,
    org_id: RecordId,
    db: DbSession,
    principal: OrgAdmin,
    form: FormData,
) -> Response:
    """Save org changes."""
    service = OrgService(db, principal)
    try:
        org = service.update(
            org_id,
            name=form.get("name", ""),
            code=form.get("code", ""),
            intune_groups=form.get("intune_groups", ""),
        )
    except ValidationError as exc:
        context = {"org": service.get(org_id), "values": form, "errors": exc.errors}
        return render(request, "admin/org_form.html", context, status_code=422)
    flash(request, f"Org {org.name} saved.")
    return RedirectResponse("/admin/orgs", status_code=303)


@router.post("/{org_id}/active")
def set_org_active(
    request: Request,
    org_id: RecordId,
    db: DbSession,
    principal: OrgAdmin,
    form: FormData,
) -> Response:
    """Deactivate or reactivate an org."""
    org = OrgService(db, principal).set_active(org_id, checkbox(form, "active"))
    flash(request, f"Org {org.name} {'reactivated' if org.active else 'deactivated'}.")
    return RedirectResponse("/admin/orgs", status_code=303)
