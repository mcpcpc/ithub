"""Server-side sign-in sessions: issue, resolve and revoke."""

import hashlib
import secrets
from datetime import timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from ithub.db.models import User, UserSession
from ithub.timeutil import utcnow


def hash_token(token: str) -> str:
    """Return the stored form of a session token (SHA-256 hex)."""
    return hashlib.sha256(token.encode()).hexdigest()


class SessionStore:
    """Issues opaque tokens for the cookie and keeps their hashes in the database."""

    def __init__(self, session: Session, *, max_age_seconds: int) -> None:
        self._session = session
        self._max_age = timedelta(seconds=max_age_seconds)

    def issue(self, user: User) -> str:
        """Create a session for ``user`` and return the raw token for the cookie."""
        cutoff = utcnow() - self._max_age
        self._session.execute(
            delete(UserSession).where(
                UserSession.user_id == user.id, UserSession.created_at < cutoff
            )
        )
        token = secrets.token_urlsafe(32)
        self._session.add(UserSession(token_hash=hash_token(token), user_id=user.id))
        self._session.commit()
        return token

    def resolve(self, token: str) -> User | None:
        """Return the active user for a live, unexpired, unrevoked token."""
        row = self._session.scalar(
            select(UserSession).where(UserSession.token_hash == hash_token(token))
        )
        if row is None or row.revoked_at is not None:
            return None
        if row.created_at < utcnow() - self._max_age:
            return None
        user = self._session.get(User, row.user_id)
        if user is None or not user.active:
            return None
        return user

    def revoke(self, token: str) -> None:
        """Revoke one session (sign-out)."""
        revoke_sessions(self._session, token_hashes=[hash_token(token)])
        self._session.commit()


def revoke_sessions(
    session: Session,
    *,
    user_id: int | None = None,
    token_hashes: list[str] | None = None,
    keep_token_hash: str | None = None,
) -> None:
    """Revoke sessions by user (optionally keeping one) or by token hash.

    The caller commits; this runs inside its transaction.
    """
    query = update(UserSession).where(UserSession.revoked_at.is_(None))
    if user_id is not None:
        query = query.where(UserSession.user_id == user_id)
    if token_hashes is not None:
        query = query.where(UserSession.token_hash.in_(token_hashes))
    if keep_token_hash is not None:
        query = query.where(UserSession.token_hash != keep_token_hash)
    session.execute(query.values(revoked_at=utcnow()))
