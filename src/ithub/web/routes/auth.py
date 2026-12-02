"""Sign-in, sign-out and self-service password change."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response

from ithub.auth.csrf import csrf_protect, rotate_csrf_token
from ithub.auth.dependencies import (
    CurrentPrincipal,
    CurrentUser,
    DbSession,
    Hasher,
    get_optional_user,
    refresh_fingerprint,
    sign_in,
)
from ithub.db.models import User
from ithub.services.common import ValidationError
from ithub.services.users import AuthService, UserService
from ithub.web.forms import FormData
from ithub.web.templating import flash, render

router = APIRouter(dependencies=[Depends(csrf_protect)])


def safe_next(target: str | None) -> str:
    """Return ``target`` if it is a local path, otherwise ``/`` (no open redirects)."""
    if (
        not target
        or not target.startswith("/")
        or target.startswith("//")
        or "\\" in target
    ):
        return "/"
    return target


@router.get("/login")
def login_page(
    request: Request, user: User | None = Depends(get_optional_user), next: str = "/"
) -> Response:
    """Show the sign-in form (or skip it when already signed in)."""
    if user is not None:
        return RedirectResponse(safe_next(next), status_code=303)
    return render(request, "login.html", {"next": safe_next(next)})


@router.post("/login")
def login(request: Request, db: DbSession, hasher: Hasher, form: FormData) -> Response:
    """Verify credentials and start a session."""
    username = form.get("username", "")
    target = safe_next(form.get("next"))
    user = AuthService(db, hasher).authenticate(username, form.get("password", ""))
    if user is None:
        return render(
            request,
            "login.html",
            {
                "next": target,
                "username": username,
                "error": "Invalid username or password.",
            },
            status_code=401,
        )
    sign_in(request, user)
    rotate_csrf_token(request.session)
    return RedirectResponse(target, status_code=303)


@router.post("/logout")
def logout(request: Request) -> Response:
    """End the session."""
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.get("/account/password")
def password_page(request: Request, _user: CurrentUser) -> Response:
    """Show the change-password form."""
    return render(request, "account/password.html", {"errors": {}})


@router.post("/account/password")
def change_password(
    request: Request,
    db: DbSession,
    hasher: Hasher,
    principal: CurrentPrincipal,
    form: FormData,
) -> Response:
    """Change the signed-in user's password and keep this session valid."""
    errors: dict[str, str] = {}
    if form.get("password", "") != form.get("password_confirm", ""):
        errors["password_confirm"] = "Passwords do not match."  # noqa: S105
    else:
        try:
            user = UserService(db, principal, hasher).change_own_password(
                form.get("current_password", ""), form.get("password", "")
            )
        except ValidationError as exc:
            errors = exc.errors
        else:
            refresh_fingerprint(request, user)
            flash(request, "Password changed.")
            return RedirectResponse("/", status_code=303)
    return render(request, "account/password.html", {"errors": errors}, status_code=422)
