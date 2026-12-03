"""FastAPI dependencies for database sessions, the current user and RBAC."""

from collections.abc import Callable, Iterator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from ithub.auth.passwords import PasswordHasher
from ithub.config import Settings
from ithub.db.models import User
from ithub.domain.roles import Permission, Principal
from ithub.services.common import PermissionDeniedError
from ithub.services.sessions import SessionStore, hash_token
from ithub.services.users import principal_for

SESSION_TOKEN_KEY = "sid"  # noqa: S105 - a session key name, not a secret


class LoginRequiredError(Exception):
    """Raised when a page needs a signed-in user; handled as a redirect to /login."""


def get_settings(request: Request) -> Settings:
    """Return the application settings."""
    return request.app.state.settings


def get_hasher(request: Request) -> PasswordHasher:
    """Return the configured password hasher."""
    return request.app.state.hasher


def get_db(request: Request) -> Iterator[Session]:
    """Yield a database session for the duration of one request."""
    session = request.app.state.session_factory()
    try:
        yield session
    finally:
        session.close()


DbSession = Annotated[Session, Depends(get_db)]
AppSettings = Annotated[Settings, Depends(get_settings)]
Hasher = Annotated[PasswordHasher, Depends(get_hasher)]


def session_store(db: Session, settings: Settings) -> SessionStore:
    """Return the server-side session store for this request."""
    return SessionStore(db, max_age_seconds=settings.session_max_age)


def current_token_hash(request: Request) -> str | None:
    """Return the hash of this browser's session token, if it has one."""
    token = request.session.get(SESSION_TOKEN_KEY)
    return hash_token(token) if token else None


def get_optional_user(
    request: Request, db: DbSession, settings: AppSettings
) -> User | None:
    """Return the signed-in user, or None when the session is absent or revoked.

    Sessions end on sign-out, password change or reset, deactivation, or
    expiry; a copied cookie stops working at the same moment.
    """
    token = request.session.get(SESSION_TOKEN_KEY)
    if not token:
        return None
    user = session_store(db, settings).resolve(token)
    if user is None:
        request.session.pop(SESSION_TOKEN_KEY, None)
        return None
    request.state.user = user
    return user


def get_current_user(user: Annotated[User | None, Depends(get_optional_user)]) -> User:
    """Return the signed-in user or raise LoginRequiredError."""
    if user is None:
        raise LoginRequiredError()
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def get_principal(user: CurrentUser) -> Principal:
    """Return the authorization principal for the signed-in user."""
    return principal_for(user)


CurrentPrincipal = Annotated[Principal, Depends(get_principal)]


def require_permission(permission: Permission) -> Callable[[Principal], Principal]:
    """Build a dependency that returns the principal only if it has ``permission``."""

    def dependency(principal: CurrentPrincipal) -> Principal:
        if not principal.can(permission):
            raise PermissionDeniedError(f"Missing permission {permission}.")
        return principal

    return dependency


def sign_in(request: Request, db: Session, settings: Settings, user: User) -> None:
    """Start a fresh server-side session for ``user`` in this browser."""
    request.session.clear()
    request.session[SESSION_TOKEN_KEY] = session_store(db, settings).issue(user)


def sign_out(request: Request, db: Session, settings: Settings) -> None:
    """Revoke this browser's session and clear the cookie."""
    token = request.session.get(SESSION_TOKEN_KEY)
    if token:
        session_store(db, settings).revoke(token)
    request.session.clear()
