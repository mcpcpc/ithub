"""Sign-in, sign-out and self-service password change."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response

from ithub.auth.csrf import csrf_protect, rotate_csrf_token
from ithub.auth.dependencies import (
    AppSettings,
    CurrentPrincipal,
    CurrentUser,
    DbSession,
    Hasher,
    current_token_hash,
    get_optional_user,
    sign_in,
    sign_out,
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
def login(
    request: Request,
    db: DbSession,
    hasher: Hasher,
    settings: AppSettings,
    form: FormData,
) -> Response:
    """Verify credentials and start a server-side session."""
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
                "error": "That username and password don't match an active account.",
            },
            status_code=401,
        )
    sign_in(request, db, settings, user)
    rotate_csrf_token(request.session)
    return RedirectResponse(target, status_code=303)


@router.post("/logout")
def logout(request: Request, db: DbSession, settings: AppSettings) -> Response:
    """End this browser's session on the server and clear the cookie."""
    sign_out(request, db, settings)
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
    """Change the signed-in user's password; other sessions end, this one stays."""
    errors: dict[str, str] = {}
    if form.get("password", "") != form.get("password_confirm", ""):
        errors["password_confirm"] = "The two new passwords don't match."  # noqa: S105
    else:
        try:
            UserService(db, principal, hasher).change_own_password(
                form.get("current_password", ""),
                form.get("password", ""),
                keep_token_hash=current_token_hash(request),
            )
        except ValidationError as exc:
            errors = exc.errors
        else:
            flash(request, "Password changed. Other devices have been signed out.")
            return RedirectResponse("/", status_code=303)
    return render(request, "account/password.html", {"errors": errors}, status_code=422)
