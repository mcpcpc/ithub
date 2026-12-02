"""FastAPI dependencies for database sessions, the current user and RBAC."""

from collections.abc import Callable, Iterator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from ithub.auth.passwords import PasswordHasher, session_fingerprint
from ithub.config import Settings
from ithub.db.models import User
from ithub.domain.roles import Permission, Principal
from ithub.services.common import PermissionDeniedError
from ithub.services.users import AuthService, principal_for

SESSION_USER_KEY = "uid"
SESSION_FINGERPRINT_KEY = "pwf"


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


def get_optional_user(request: Request, db: DbSession, hasher: Hasher) -> User | None:
    """Return the signed-in user, or None when the session is absent or stale.

    The session becomes stale when the account is deactivated or its password
    changes, which signs the user out everywhere.
    """
    user_id = request.session.get(SESSION_USER_KEY)
    if user_id is None:
        return None
    user = AuthService(db, hasher).load_active_user(int(user_id))
    if user is None or request.session.get(
        SESSION_FINGERPRINT_KEY
    ) != session_fingerprint(user.password_hash):
        request.session.pop(SESSION_USER_KEY, None)
        request.session.pop(SESSION_FINGERPRINT_KEY, None)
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


def sign_in(request: Request, user: User) -> None:
    """Start a fresh session for ``user``."""
    request.session.clear()
    request.session[SESSION_USER_KEY] = user.id
    request.session[SESSION_FINGERPRINT_KEY] = session_fingerprint(user.password_hash)


def refresh_fingerprint(request: Request, user: User) -> None:
    """Keep the current session valid after the user changes their own password."""
    request.session[SESSION_FINGERPRINT_KEY] = session_fingerprint(user.password_hash)
