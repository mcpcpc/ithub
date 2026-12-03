"""Synchronizer-token CSRF protection for cookie-authenticated form posts."""

import hmac
import secrets
from collections.abc import MutableMapping
from typing import Any

from fastapi import HTTPException, Request, status

CSRF_SESSION_KEY = "csrf"
CSRF_FORM_FIELD = "csrf_token"
CSRF_HEADER = "x-csrf-token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})


def csrf_token(session: MutableMapping[str, Any]) -> str:
    """Return the session's CSRF token, creating one if needed."""
    token = session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token
    return token


def rotate_csrf_token(session: MutableMapping[str, Any]) -> str:
    """Replace the session's CSRF token (call after sign-in)."""
    session[CSRF_SESSION_KEY] = secrets.token_urlsafe(32)
    return session[CSRF_SESSION_KEY]


def is_valid_token(session: MutableMapping[str, Any], provided: str | None) -> bool:
    """Compare ``provided`` with the session token in constant time."""
    expected = session.get(CSRF_SESSION_KEY)
    if not expected or not provided:
        return False
    return hmac.compare_digest(str(expected), str(provided))


async def csrf_protect(request: Request) -> None:
    """FastAPI dependency: reject unsafe requests without a matching token.

    The token is read from the ``X-CSRF-Token`` header (sent by HTMX) or the
    ``csrf_token`` form field (regular form posts).
    """
    if request.method in SAFE_METHODS:
        return
    provided = request.headers.get(CSRF_HEADER)
    if not provided:
        form = await request.form()
        value = form.get(CSRF_FORM_FIELD)
        provided = value if isinstance(value, str) else None
    if not is_valid_token(request.session, provided):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Your session expired. Reload the page."
        )
