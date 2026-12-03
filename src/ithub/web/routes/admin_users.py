"""User account management pages (administrators only)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from ithub.auth.csrf import csrf_protect
from ithub.auth.dependencies import (
    AppSettings,
    DbSession,
    Hasher,
    current_token_hash,
    require_permission,
)
from ithub.db.models import User
from ithub.domain.roles import Permission, Principal, Role
from ithub.services.common import ValidationError
from ithub.services.orgs import OrgService
from ithub.services.users import UserInput, UserService
from ithub.web.forms import FormData, RecordId, checkbox, optional_int, page_number
from ithub.web.templating import flash, render

router = APIRouter(prefix="/admin/users", dependencies=[Depends(csrf_protect)])
UserAdmin = Annotated[Principal, Depends(require_permission(Permission.USER_MANAGE))]


def _context(
    db: Session,
    principal: Principal,
    *,
    user: User | None = None,
    values: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
) -> dict:
    return {
        "user": user,
        "values": values or {},
        "errors": errors or {},
        "roles": list(Role),
        "orgs": OrgService(db, principal).list(include_inactive=True),
    }


def _input(form: dict[str, str]) -> UserInput:
    return UserInput(
        display_name=form.get("display_name", ""),
        email=form.get("email", ""),
        role=form.get("role", ""),
        org_id=optional_int(form.get("org_id")),
    )


@router.get("")
def list_users(
    request: Request,
    db: DbSession,
    principal: UserAdmin,
    hasher: Hasher,
    settings: AppSettings,
) -> Response:
    """List and search accounts, active first."""
    q = request.query_params.get("q", "")[:100]
    page = UserService(db, principal, hasher).search(
        q, page_number(request.query_params.get("page")), settings.page_size
    )
    return render(request, "admin/users.html", {"page": page, "q": q})


@router.get("/new")
def new_user_page(request: Request, db: DbSession, principal: UserAdmin) -> Response:
    """Show the create-account form."""
    context = _context(db, principal, values={"role": Role.USER.value})
    return render(request, "admin/user_form.html", context)


@router.post("/new")
def create_user(
    request: Request,
    db: DbSession,
    principal: UserAdmin,
    hasher: Hasher,
    form: FormData,
) -> Response:
    """Create an account."""
    try:
        user = UserService(db, principal, hasher).create(
            username=form.get("username", ""),
            password=form.get("password", ""),
            data=_input(form),
        )
    except ValidationError as exc:
        safe_values = {k: v for k, v in form.items() if k != "password"}
        context = _context(db, principal, values=safe_values, errors=exc.errors)
        return render(request, "admin/user_form.html", context, status_code=422)
    flash(request, f"Account {user.username} created.")
    return RedirectResponse("/admin/users", status_code=303)


@router.get("/{user_id}/edit")
def edit_user_page(
    request: Request,
    user_id: RecordId,
    db: DbSession,
    principal: UserAdmin,
    hasher: Hasher,
) -> Response:
    """Show the edit form for an account."""
    user = UserService(db, principal, hasher).get(user_id)
    values = {
        "display_name": user.display_name,
        "email": user.email,
        "role": user.role,
        "org_id": str(user.org_id or ""),
    }
    return render(
        request,
        "admin/user_form.html",
        _context(db, principal, user=user, values=values),
    )


@router.post("/{user_id}/edit")
def update_user(
    request: Request,
    user_id: RecordId,
    db: DbSession,
    principal: UserAdmin,
    hasher: Hasher,
    form: FormData,
) -> Response:
    """Save account changes."""
    service = UserService(db, principal, hasher)
    try:
        user = service.update(user_id, _input(form))
    except ValidationError as exc:
        context = _context(
            db, principal, user=service.get(user_id), values=form, errors=exc.errors
        )
        return render(request, "admin/user_form.html", context, status_code=422)
    flash(request, f"Account {user.username} saved.")
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/{user_id}/active")
def set_user_active(
    request: Request,
    user_id: RecordId,
    db: DbSession,
    principal: UserAdmin,
    hasher: Hasher,
    form: FormData,
) -> Response:
    """Deactivate or reactivate an account."""
    try:
        user = UserService(db, principal, hasher).set_active(
            user_id, checkbox(form, "active")
        )
    except ValidationError as exc:
        flash(request, next(iter(exc.errors.values())), "error")
        return RedirectResponse("/admin/users", status_code=303)
    flash(
        request,
        f"Account {user.username} {'reactivated' if user.active else 'deactivated'}.",
    )
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/{user_id}/password")
def reset_password(
    request: Request,
    user_id: RecordId,
    db: DbSession,
    principal: UserAdmin,
    hasher: Hasher,
    form: FormData,
) -> Response:
    """Set a new password for an account; its existing sessions end."""
    service = UserService(db, principal, hasher)
    try:
        user = service.reset_password(
            user_id,
            form.get("password", ""),
            keep_token_hash=(
                current_token_hash(request) if user_id == principal.id else None
            ),
        )
    except ValidationError as exc:
        user = service.get(user_id)
        values = {
            "display_name": user.display_name,
            "email": user.email,
            "role": user.role,
            "org_id": str(user.org_id or ""),
        }
        context = _context(db, principal, user=user, values=values, errors=exc.errors)
        return render(request, "admin/user_form.html", context, status_code=422)
    flash(request, f"Password reset for {user.username}. Their other sessions ended.")
    return RedirectResponse("/admin/users", status_code=303)
