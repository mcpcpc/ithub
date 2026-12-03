"""User account management and authentication."""

from __future__ import annotations

import functools
import re
import secrets
from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ithub.auth.passwords import PasswordHasher
from ithub.db.models import Org, User
from ithub.domain.accounts import (
    normalize_username,
    validate_password,
    validate_username,
)
from ithub.domain.events import UserCreated, UserPasswordChanged, UserUpdated
from ithub.domain.roles import Permission, Principal, Role
from ithub.events.outbox import record_event
from ithub.services.common import (
    NotFoundError,
    Page,
    ValidationError,
    diff,
    flush_or_invalid,
    paginate,
    require,
    text_field,
)
from ithub.services.sessions import revoke_sessions

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_STAFF_ROLES = (Role.MANAGER.value, Role.ADMIN.value)
_USERNAME_TAKEN = {"username": "This username is taken."}


@functools.cache
def _dummy_hash(hasher: PasswordHasher) -> str:
    """Hash of a random value, verified for unknown usernames so timing matches."""
    return hasher.hash(secrets.token_hex(16))


def principal_for(user: User) -> Principal:
    """Build the authorization principal for a user account."""
    return Principal(id=user.id, role=Role(user.role), org_id=user.org_id)


@dataclass(frozen=True)
class UserInput:
    """Editable account attributes submitted by an administrator."""

    display_name: str
    email: str
    role: str
    org_id: int | None


class UserService:
    """Administrator operations on user accounts, plus self-service password change."""

    def __init__(
        self, session: Session, principal: Principal, hasher: PasswordHasher
    ) -> None:
        self._session = session
        self._principal = principal
        self._hasher = hasher

    # Queries --------------------------------------------------------------

    def list(self, *, include_inactive: bool = True) -> list[User]:
        """Return all accounts ordered by username (administrators only)."""
        require(self._principal, Permission.USER_MANAGE)
        query = select(User).order_by(User.username)
        if not include_inactive:
            query = query.where(User.active.is_(True))
        return list(self._session.scalars(query))

    def search(self, q: str = "", page: int = 1, per_page: int = 50) -> Page[User]:
        """Return one page of accounts matching ``q`` by username or name."""
        require(self._principal, Permission.USER_MANAGE)
        query = select(User).order_by(User.active.desc(), User.username)
        if term := q.strip().casefold():
            query = query.where(
                or_(
                    func.casefold(User.username).contains(term, autoescape=True),
                    func.casefold(User.display_name).contains(term, autoescape=True),
                )
            )
        return paginate(self._session, query, page, per_page)

    def list_assignable(self) -> list[User]:
        """Return active accounts that can own assets (IT staff only)."""
        require(self._principal, Permission.ASSET_WRITE)
        query = select(User).where(User.active.is_(True)).order_by(User.username)
        return list(self._session.scalars(query))

    def list_technicians(self) -> list[User]:
        """Return active managers and administrators who can be assigned requests."""
        require(self._principal, Permission.REQUEST_MANAGE)
        query = (
            select(User)
            .where(User.active.is_(True), User.role.in_(_STAFF_ROLES))
            .order_by(User.username)
        )
        return list(self._session.scalars(query))

    def get(self, user_id: int) -> User:
        """Return one account (administrators only)."""
        require(self._principal, Permission.USER_MANAGE)
        user = self._session.get(User, user_id)
        if user is None:
            raise NotFoundError("User not found.")
        return user

    # Commands -------------------------------------------------------------

    def create(self, *, username: str, password: str, data: UserInput) -> User:
        """Create an account."""
        require(self._principal, Permission.USER_MANAGE)
        username = normalize_username(username)
        errors, display_name, email = self._validate(data, current=None)
        if username_error := validate_username(username):
            errors["username"] = username_error
        elif self._session.scalar(select(User.id).where(User.username == username)):
            errors["username"] = _USERNAME_TAKEN["username"]
        if password_error := validate_password(password):
            errors["password"] = password_error
        if errors:
            raise ValidationError(errors)
        user = User(
            username=username,
            display_name=display_name,
            email=email,
            password_hash=self._hasher.hash(password),
            role=Role(data.role).value,
            org_id=data.org_id,
        )
        self._session.add(user)
        flush_or_invalid(self._session, _USERNAME_TAKEN)
        record_event(
            self._session,
            UserCreated(
                entity_id=user.id,
                actor_id=self._principal.id,
                changes={
                    "username": username,
                    "role": user.role,
                    "org_id": user.org_id,
                },
            ),
        )
        self._session.commit()
        return user

    def update(self, user_id: int, data: UserInput) -> User:
        """Change an account's profile, role or org.

        Demoting a technician to a regular user releases their open requests
        back to the queue so nothing is orphaned.
        """
        user = self.get(user_id)
        errors, display_name, email = self._validate(data, current=user)
        new_role = data.role
        if "role" not in errors and new_role != user.role:
            if user.id == self._principal.id:
                errors["role"] = "You cannot change your own role."
            elif user.role == Role.ADMIN and self._is_last_admin(user):
                errors["role"] = "Keep at least one active administrator."
        if errors:
            raise ValidationError(errors)
        changes = diff(
            {"role": user.role, "org_id": user.org_id},
            {"role": Role(new_role).value, "org_id": data.org_id},
        )
        # Profile fields are PII: record only that they changed, never the values.
        for field, new in (("display_name", display_name), ("email", email)):
            if getattr(user, field) != new:
                changes[field] = {"changed": True}
        if not changes:
            return user
        demoted = user.role in _STAFF_ROLES and new_role not in _STAFF_ROLES
        user.display_name, user.email = display_name, email
        user.role, user.org_id = Role(new_role).value, data.org_id
        record_event(
            self._session,
            UserUpdated(
                entity_id=user.id, actor_id=self._principal.id, changes=changes
            ),
        )
        if demoted:
            self._release_assignments(user.id)
        self._session.commit()
        return user

    def set_active(self, user_id: int, active: bool) -> User:
        """Deactivate or reactivate an account.

        Deactivation ends every session and releases open requests assigned
        to the account.
        """
        user = self.get(user_id)
        if not active:
            if user.id == self._principal.id:
                raise ValidationError(
                    {"active": "You cannot deactivate your own account."}
                )
            if user.role == Role.ADMIN and self._is_last_admin(user):
                raise ValidationError(
                    {"active": "Keep at least one active administrator."}
                )
        if user.active == active:
            return user
        changes = diff({"active": user.active}, {"active": active})
        user.active = active
        record_event(
            self._session,
            UserUpdated(
                entity_id=user.id, actor_id=self._principal.id, changes=changes
            ),
        )
        if not active:
            revoke_sessions(self._session, user_id=user.id)
            self._release_assignments(user.id)
        self._session.commit()
        return user

    def reset_password(
        self, user_id: int, new_password: str, *, keep_token_hash: str | None = None
    ) -> User:
        """Set a new password for any account and end its sessions.

        ``keep_token_hash`` keeps the caller's own session alive when an
        administrator resets their own password.
        """
        user = self.get(user_id)
        self._set_password(user, new_password, keep_token_hash=keep_token_hash)
        return user

    def change_own_password(
        self,
        current_password: str,
        new_password: str,
        *,
        keep_token_hash: str | None = None,
    ) -> User:
        """Let the signed-in user change their own password; other sessions end."""
        user = self._session.get(User, self._principal.id)
        if user is None:
            raise NotFoundError("User not found.")
        if not self._hasher.verify(user.password_hash, current_password):
            raise ValidationError(
                {"current_password": "Current password is incorrect."}
            )
        self._set_password(user, new_password, keep_token_hash=keep_token_hash)
        return user

    # Helpers --------------------------------------------------------------

    def _set_password(
        self, user: User, new_password: str, *, keep_token_hash: str | None
    ) -> None:
        if password_error := validate_password(new_password):
            raise ValidationError({"password": password_error})
        user.password_hash = self._hasher.hash(new_password)
        record_event(
            self._session,
            UserPasswordChanged(entity_id=user.id, actor_id=self._principal.id),
        )
        revoke_sessions(self._session, user_id=user.id, keep_token_hash=keep_token_hash)
        self._session.commit()

    def _release_assignments(self, user_id: int) -> None:
        # Imported here: requests depends on assets, which would cycle at import.
        from ithub.services.requests import RequestService

        RequestService(self._session, self._principal).release_assignments(user_id)

    def _is_last_admin(self, user: User) -> bool:
        others = self._session.scalar(
            select(func.count())
            .select_from(User)
            .where(
                User.role == Role.ADMIN.value,
                User.active.is_(True),
                User.id != user.id,
            )
        )
        return not others

    def _validate(
        self, data: UserInput, *, current: User | None
    ) -> tuple[dict[str, str], str, str]:
        errors: dict[str, str] = {}
        display_name = text_field(
            errors,
            "display_name",
            data.display_name,
            max_length=120,
            required=True,
            required_message="Display name is required.",
        )
        email = text_field(errors, "email", data.email, max_length=254)
        if email and "email" not in errors and not _EMAIL.match(email):
            errors["email"] = "Enter an email address like name@example.com."
        try:
            role = Role(data.role)
        except ValueError:
            errors["role"] = "Pick a role."
            return errors, display_name, email
        if data.org_id is None:
            if role is Role.USER:
                errors["org_id"] = "Users must belong to an org."
        else:
            org = self._session.get(Org, data.org_id)
            unchanged = current is not None and current.org_id == data.org_id
            if org is None or (not org.active and not unchanged):
                errors["org_id"] = "Pick an active org."
        return errors, display_name, email


class AuthService:
    """Verifies credentials for sign-in."""

    def __init__(self, session: Session, hasher: PasswordHasher) -> None:
        self._session = session
        self._hasher = hasher

    def authenticate(self, username: str, password: str) -> User | None:
        """Return the active user matching the credentials, or None."""
        user = self._session.scalar(
            select(User).where(User.username == normalize_username(username))
        )
        if user is None:
            self._hasher.verify(_dummy_hash(self._hasher), password)
            return None
        if not self._hasher.verify(user.password_hash, password) or not user.active:
            return None
        if self._hasher.needs_rehash(user.password_hash):
            user.password_hash = self._hasher.hash(password)
            self._session.commit()
        return user


def create_admin_account(
    session: Session,
    hasher: PasswordHasher,
    *,
    username: str,
    display_name: str,
    password: str,
) -> User:
    """Bootstrap an administrator account (used by the CLI, bypasses RBAC)."""
    username = normalize_username(username)
    errors: dict[str, str] = {}
    if username_error := validate_username(username):
        errors["username"] = username_error
    elif session.scalar(select(User.id).where(User.username == username)):
        errors["username"] = _USERNAME_TAKEN["username"]
    if password_error := validate_password(password):
        errors["password"] = password_error
    display_name = text_field(
        errors,
        "display_name",
        display_name,
        max_length=120,
        required=True,
        required_message="Display name is required.",
    )
    if errors:
        raise ValidationError(errors)
    user = User(
        username=username,
        display_name=display_name,
        password_hash=hasher.hash(password),
        role=Role.ADMIN.value,
    )
    session.add(user)
    flush_or_invalid(session, _USERNAME_TAKEN)
    record_event(
        session,
        UserCreated(
            entity_id=user.id,
            actor_id=None,
            changes={"username": username, "role": user.role, "org_id": None},
        ),
    )
    session.commit()
    return user
