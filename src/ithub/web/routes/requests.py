"""Asset request (ticket) pages: list, submit, detail, triage and comments."""

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ithub.auth.csrf import csrf_protect
from ithub.auth.dependencies import AppSettings, CurrentPrincipal, DbSession, Hasher
from ithub.db.models import Asset
from ithub.domain.policies import asset_scope
from ithub.domain.requests import RequestStatus, RequestType
from ithub.domain.roles import Permission, Principal
from ithub.services.assets import AssetService
from ithub.services.audit import reference_labels
from ithub.services.common import (
    ConflictError,
    NotFoundError,
    ValidationError,
    require,
)
from ithub.services.locations import LocationService
from ithub.services.orgs import OrgService
from ithub.services.requests import (
    RequestFilters,
    RequestInput,
    RequestScope,
    RequestService,
)
from ithub.services.users import UserService
from ithub.web.forms import FormData, RecordId, optional_int, page_number
from ithub.web.presenters import present_history
from ithub.web.routes.auth import safe_next
from ithub.web.templating import flash, is_htmx, render

router = APIRouter(prefix="/requests", dependencies=[Depends(csrf_protect)])

STATUS_MESSAGES = {
    "in_progress": "Work has started.",
    "open": "Moved back to open.",
    "fulfilled": "Marked fulfilled.",
    "rejected": "Request rejected.",
    "cancelled": "Request cancelled.",
}


@router.get("")
def list_requests(
    request: Request, db: DbSession, principal: CurrentPrincipal, settings: AppSettings
) -> Response:
    """List and search requests: users see their own; IT staff can switch scope."""
    params = request.query_params
    is_manager = principal.can(Permission.REQUEST_MANAGE)
    default_scope = RequestScope.ALL if is_manager else RequestScope.MINE
    try:
        scope = RequestScope(params.get("scope") or default_scope)
    except ValueError:
        scope = default_scope
    q = params.get("q", "")[:100]
    # status: "" = still open (open + in progress), "any" = everything, else one.
    status = params.get("status", "")
    if status == "any":
        filters = RequestFilters(scope=scope, q=q)
    elif status in set(RequestStatus):
        filters = RequestFilters(scope=scope, status=status, q=q)
    else:
        status = ""
        filters = RequestFilters(scope=scope, open_only=True, q=q)
    page = RequestService(db, principal, page_size=settings.page_size).search(
        filters, page_number(params.get("page"))
    )
    context = {
        "page": page,
        "scope": scope,
        "status": status,
        "q": q,
        "scopes": list(RequestScope) if is_manager else [RequestScope.MINE],
        "statuses": list(RequestStatus),
    }
    if is_htmx(request) and request.headers.get("hx-target") == "request-results":
        return render(request, "requests/_results.html", context)
    return render(request, "requests/list.html", context)


def _pickable_assets(db: Session, principal: Principal) -> list[Asset]:
    """Assets offered as suggestions on the request form: owned first, then org's."""
    scope = asset_scope(principal)
    query = select(Asset).where(Asset.status != "retired")
    if not scope.unrestricted:
        visible = [Asset.owner_id == principal.id]
        if scope.org_id is not None:
            visible.append(Asset.org_id == scope.org_id)
        query = query.where(or_(*visible))
    query = query.order_by((Asset.owner_id == principal.id).desc(), Asset.asset_tag)
    return list(db.scalars(query.limit(200)))


def _form_context(
    db: Session, principal: Principal, *, values: dict[str, str], errors: dict[str, str]
) -> dict[str, Any]:
    return {
        "values": values,
        "errors": errors,
        "types": list(RequestType),
        "orgs": OrgService(db, principal).list(),
        "locations": LocationService(db, principal).options(
            optional_int(values.get("target_org_id")) or principal.org_id
        ),
        "suggested_assets": _pickable_assets(db, principal),
    }


@router.get("/new")
def new_request_page(
    request: Request, db: DbSession, principal: CurrentPrincipal
) -> Response:
    """Show the submit-request form, optionally pre-filled with an asset."""
    request_type = request.query_params.get("type", RequestType.REPAIR.value)
    if request_type not in set(RequestType):
        request_type = RequestType.REPAIR.value
    values = {"request_type": request_type}
    asset_id = optional_int(request.query_params.get("asset_id"))
    if asset_id is not None:
        try:
            values["asset_tag"] = AssetService(db, principal).get(asset_id).asset_tag
        except NotFoundError:
            pass
    context = _form_context(db, principal, values=values, errors={})
    return render(request, "requests/form.html", context)


@router.get("/location-options")
def request_location_options(
    request: Request, db: DbSession, principal: CurrentPrincipal
) -> Response:
    """Return the location choices for the org picked on the request form (HTMX)."""
    params = request.query_params
    org_id = optional_int(params.get("target_org_id")) or principal.org_id
    context = {
        "locations": LocationService(db, principal).options(org_id),
        "selected": optional_int(params.get("target_location_id")),
        "blank": "Keep current location",
    }
    return render(request, "locations/_options.html", context)


@router.post("/new")
def submit_request(
    request: Request, db: DbSession, principal: CurrentPrincipal, form: FormData
) -> Response:
    """Submit a request or redisplay the form with errors."""
    errors: dict[str, str] = {}
    asset_id = None
    if tag := form.get("asset_tag", "").strip():
        try:
            asset_id = AssetService(db, principal).get_by_tag(tag).id
        except NotFoundError:
            errors["asset_id"] = "No asset with that tag is visible to you."
    if not errors:
        try:
            created = RequestService(db, principal).submit(
                RequestInput(
                    request_type=form.get("request_type", ""),
                    title=form.get("title", ""),
                    description=form.get("description", ""),
                    asset_id=asset_id,
                    target_org_id=optional_int(form.get("target_org_id")),
                    target_location_id=optional_int(form.get("target_location_id")),
                )
            )
        except ValidationError as exc:
            errors = exc.errors
        else:
            flash(request, f"Request #{created.id} submitted. IT will pick it up.")
            return RedirectResponse(f"/requests/{created.id}", status_code=303)
    context = _form_context(db, principal, values=form, errors=errors)
    return render(request, "requests/form.html", context, status_code=422)


def _detail_context(
    db: Session,
    principal: Principal,
    hasher: Hasher,
    request_id: int,
    errors: dict[str, str],
    body: str = "",
) -> dict[str, Any]:
    service = RequestService(db, principal)
    ticket = service.get(request_id)
    entries = service.history(request_id)
    is_manager = principal.can(Permission.REQUEST_MANAGE)
    return {
        "ticket": ticket,
        "comments": service.comments(request_id),
        "history": present_history(entries, reference_labels(db, entries)),
        "transitions": service.transitions_for(ticket),
        "technicians": (
            UserService(db, principal, hasher).list_technicians() if is_manager else []
        ),
        "errors": errors,
        "body": body,
    }


@router.get("/{request_id}")
def request_detail(
    request: Request,
    request_id: RecordId,
    db: DbSession,
    principal: CurrentPrincipal,
    hasher: Hasher,
) -> Response:
    """Show a request with its comments, status actions and history."""
    context = _detail_context(db, principal, hasher, request_id, {})
    return render(request, "requests/detail.html", context)


@router.post("/{request_id}/status")
def change_status(
    request: Request,
    request_id: RecordId,
    db: DbSession,
    principal: CurrentPrincipal,
    hasher: Hasher,
    form: FormData,
) -> Response:
    """Move a request to a new status."""
    target = form.get("status", "")
    try:
        ticket = RequestService(db, principal).change_status(request_id, target)
    except ValidationError as exc:
        context = _detail_context(db, principal, hasher, request_id, exc.errors)
        return render(request, "requests/detail.html", context, status_code=422)
    except ConflictError as exc:
        flash(request, str(exc), "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)
    flash(request, f"#{ticket.id}: {STATUS_MESSAGES.get(ticket.status, 'Updated.')}")
    return RedirectResponse(f"/requests/{ticket.id}", status_code=303)


@router.post("/{request_id}/assign")
def assign(
    request: Request,
    request_id: RecordId,
    db: DbSession,
    principal: CurrentPrincipal,
    hasher: Hasher,
    form: FormData,
) -> Response:
    """Assign, take, or unassign a request (IT staff only)."""
    require(principal, Permission.REQUEST_MANAGE)
    raw = form.get("assignee_id", "").strip()
    if raw == "me":
        assignee_id = principal.id
    elif raw == "":
        assignee_id = None
    else:
        assignee_id = optional_int(raw)
        if assignee_id is None:
            context = _detail_context(
                db,
                principal,
                hasher,
                request_id,
                {"assignee_id": "Pick an active IT staff member."},
            )
            return render(request, "requests/detail.html", context, status_code=422)
    service = RequestService(db, principal)
    before = service.get(request_id).assignee_id
    try:
        ticket = service.assign(request_id, assignee_id)
    except ValidationError as exc:
        context = _detail_context(db, principal, hasher, request_id, exc.errors)
        return render(request, "requests/detail.html", context, status_code=422)
    except ConflictError as exc:
        flash(request, str(exc), "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)
    if ticket.assignee_id != before:
        if ticket.assignee_id == principal.id:
            flash(request, f"You took #{ticket.id}.")
        elif ticket.assignee_id is None:
            flash(request, f"#{ticket.id} is back in the queue.")
        else:
            flash(request, f"#{ticket.id} assigned to {ticket.assignee.username}.")
    if form.get("next"):
        return RedirectResponse(safe_next(form["next"]), status_code=303)
    return RedirectResponse(f"/requests/{ticket.id}", status_code=303)


@router.post("/{request_id}/comments")
def add_comment(
    request: Request,
    request_id: RecordId,
    db: DbSession,
    principal: CurrentPrincipal,
    hasher: Hasher,
    form: FormData,
) -> Response:
    """Add a comment; HTMX callers get the re-rendered comments section."""
    service = RequestService(db, principal)
    body = form.get("body", "")
    errors: dict[str, str] = {}
    try:
        service.comment(request_id, body)
        body = ""
    except ValidationError as exc:
        errors = exc.errors
    if is_htmx(request):
        context = {
            "ticket": service.get(request_id),
            "comments": service.comments(request_id),
            "errors": errors,
            "body": body,
        }
        return render(request, "requests/_comments.html", context)
    if errors:
        context = _detail_context(db, principal, hasher, request_id, errors, body)
        return render(request, "requests/detail.html", context, status_code=422)
    return RedirectResponse(f"/requests/{request_id}#comments", status_code=303)
