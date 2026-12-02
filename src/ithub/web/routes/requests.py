"""Asset request (ticket) pages: list, submit, detail, triage and comments."""

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from ithub.auth.csrf import csrf_protect
from ithub.auth.dependencies import AppSettings, CurrentPrincipal, DbSession, Hasher
from ithub.domain.requests import RequestStatus, RequestType
from ithub.domain.roles import Permission, Principal
from ithub.services.assets import AssetService
from ithub.services.audit import reference_labels
from ithub.services.common import NotFoundError, ValidationError
from ithub.services.locations import LocationService
from ithub.services.orgs import OrgService
from ithub.services.requests import (
    RequestFilters,
    RequestInput,
    RequestScope,
    RequestService,
)
from ithub.services.users import UserService
from ithub.web.forms import FormData, optional_int, page_number
from ithub.web.templating import flash, is_htmx, render

router = APIRouter(prefix="/requests", dependencies=[Depends(csrf_protect)])


@router.get("")
def list_requests(
    request: Request, db: DbSession, principal: CurrentPrincipal, settings: AppSettings
) -> Response:
    """List requests: users see their own; IT staff can switch scope."""
    params = request.query_params
    is_manager = principal.can(Permission.REQUEST_MANAGE)
    default_scope = RequestScope.ALL if is_manager else RequestScope.MINE
    try:
        scope = RequestScope(params.get("scope") or default_scope)
    except ValueError:
        scope = default_scope
    # status: "" = still open (open + in progress), "any" = everything, else one status.
    status = params.get("status", "")
    if status == "any":
        filters = RequestFilters(scope=scope)
    elif status in set(RequestStatus):
        filters = RequestFilters(scope=scope, status=status)
    else:
        status = ""
        filters = RequestFilters(scope=scope, open_only=True)
    page = RequestService(db, principal, page_size=settings.page_size).search(
        filters, page_number(params.get("page"))
    )
    context = {
        "page": page,
        "scope": scope,
        "status": status,
        "scopes": list(RequestScope) if is_manager else [RequestScope.MINE],
        "statuses": list(RequestStatus),
    }
    return render(request, "requests/list.html", context)


def _form_context(
    db: Session, principal: Principal, *, values: dict[str, str], errors: dict[str, str]
) -> dict[str, Any]:
    return {
        "values": values,
        "errors": errors,
        "types": list(RequestType),
        "orgs": OrgService(db, principal).list(),
        "locations": LocationService(db, principal).list(),
        "my_assets": AssetService(db, principal).owned_by_me(),
    }


@router.get("/new")
def new_request_page(
    request: Request, db: DbSession, principal: CurrentPrincipal
) -> Response:
    """Show the submit-request form, optionally pre-filled with an asset."""
    values = {
        "request_type": request.query_params.get("type", RequestType.REPAIR.value)
    }
    asset_id = optional_int(request.query_params.get("asset_id"))
    if asset_id is not None:
        try:
            values["asset_tag"] = AssetService(db, principal).get(asset_id).asset_tag
        except NotFoundError:
            pass
    context = _form_context(db, principal, values=values, errors={})
    return render(request, "requests/form.html", context)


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
            flash(request, f"Request #{created.id} submitted.")
            return RedirectResponse(f"/requests/{created.id}", status_code=303)
    context = _form_context(db, principal, values=form, errors=errors)
    return render(request, "requests/form.html", context, status_code=422)


def _detail_context(
    db: Session,
    principal: Principal,
    hasher: Hasher,
    request_id: int,
    errors: dict[str, str],
) -> dict[str, Any]:
    service = RequestService(db, principal)
    ticket = service.get(request_id)
    history = service.history(request_id)
    is_manager = principal.can(Permission.REQUEST_MANAGE)
    return {
        "ticket": ticket,
        "comments": service.comments(request_id),
        "history": history,
        "labels": reference_labels(db, history),
        "transitions": service.transitions_for(ticket),
        "technicians": (
            UserService(db, principal, hasher).list_technicians() if is_manager else []
        ),
        "errors": errors,
    }


@router.get("/{request_id}")
def request_detail(
    request: Request,
    request_id: int,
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
    request_id: int,
    db: DbSession,
    principal: CurrentPrincipal,
    hasher: Hasher,
    form: FormData,
) -> Response:
    """Move a request to a new status."""
    try:
        ticket = RequestService(db, principal).change_status(
            request_id, form.get("status", "")
        )
    except ValidationError as exc:
        context = _detail_context(db, principal, hasher, request_id, exc.errors)
        return render(request, "requests/detail.html", context, status_code=422)
    flash(
        request,
        f"Request #{ticket.id} is now {RequestStatus(ticket.status).label.lower()}.",
    )
    return RedirectResponse(f"/requests/{ticket.id}", status_code=303)


@router.post("/{request_id}/assign")
def assign(
    request: Request,
    request_id: int,
    db: DbSession,
    principal: CurrentPrincipal,
    hasher: Hasher,
    form: FormData,
) -> Response:
    """Assign or unassign a request (IT staff only)."""
    raw = form.get("assignee_id", "")
    assignee_id = principal.id if raw == "me" else optional_int(raw)
    try:
        RequestService(db, principal).assign(request_id, assignee_id)
    except ValidationError as exc:
        context = _detail_context(db, principal, hasher, request_id, exc.errors)
        return render(request, "requests/detail.html", context, status_code=422)
    flash(request, "Assignment updated.")
    return RedirectResponse(f"/requests/{request_id}", status_code=303)


@router.post("/{request_id}/comments")
def add_comment(
    request: Request,
    request_id: int,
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
        context = _detail_context(db, principal, hasher, request_id, errors)
        return render(request, "requests/detail.html", context, status_code=422)
    return RedirectResponse(f"/requests/{request_id}#comments", status_code=303)
