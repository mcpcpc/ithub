"""User account management and authentication."""

import functools
import secrets
from dataclasses import dataclass

from sqlalchemy import select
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
from ithub.services.common import NotFoundError, ValidationError, clean, diff, require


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

    def list(self, *, include_inactive: bool = True) -> list[User]:
        """Return all accounts ordered by username (administrators only)."""
        require(self._principal, Permission.USER_MANAGE)
        query = select(User).order_by(User.username)
        if not include_inactive:
            query = query.where(User.active.is_(True))
        return list(self._session.scalars(query))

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
            .where(User.active.is_(True), User.role.in_([Role.MANAGER, Role.ADMIN]))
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

    def create(self, *, username: str, password: str, data: UserInput) -> User:
        """Create an account."""
        require(self._principal, Permission.USER_MANAGE)
        username = normalize_username(username)
        errors = self._validate(data)
        if username_error := validate_username(username):
            errors["username"] = username_error
        elif self._session.scalar(select(User.id).where(User.username == username)):
            errors["username"] = "This username is taken."
        if password_error := validate_password(password):
            errors["password"] = password_error
        if errors:
            raise ValidationError(errors)
        user = User(
            username=username,
            display_name=clean(data.display_name, 120),
            email=clean(data.email, 254),
            password_hash=self._hasher.hash(password),
            role=Role(data.role).value,
            org_id=data.org_id,
        )
        self._session.add(user)
        self._session.flush()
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
        """Change an account's profile, role or org."""
        user = self.get(user_id)
        errors = self._validate(data)
        if user.id == self._principal.id and data.role != user.role:
            errors["role"] = "You cannot change your own role."
        if errors:
            raise ValidationError(errors)
        display_name, email = clean(data.display_name, 120), clean(data.email, 254)
        changes = diff(
            {"role": user.role, "org_id": user.org_id},
            {"role": Role(data.role).value, "org_id": data.org_id},
        )
        # Profile fields are PII: record only that they changed, never the values.
        for field, new in (("display_name", display_name), ("email", email)):
            if getattr(user, field) != new:
                changes[field] = {"changed": True}
        if changes:
            user.display_name, user.email = display_name, email
            user.role, user.org_id = Role(data.role).value, data.org_id
            record_event(
                self._session,
                UserUpdated(
                    entity_id=user.id, actor_id=self._principal.id, changes=changes
                ),
            )
            self._session.commit()
        return user

    def set_active(self, user_id: int, active: bool) -> User:
        """Deactivate or reactivate an account; deactivation ends its sessions."""
        user = self.get(user_id)
        if user.id == self._principal.id and not active:
            raise ValidationError({"active": "You cannot deactivate your own account."})
        if user.active != active:
            changes = diff({"active": user.active}, {"active": active})
            user.active = active
            record_event(
                self._session,
                UserUpdated(
                    entity_id=user.id, actor_id=self._principal.id, changes=changes
                ),
            )
            self._session.commit()
        return user

    def reset_password(self, user_id: int, new_password: str) -> User:
        """Set a new password for any account (administrators only)."""
        user = self.get(user_id)
        self._set_password(user, new_password)
        return user

    def change_own_password(self, current_password: str, new_password: str) -> User:
        """Let the signed-in user change their own password."""
        user = self._session.get(User, self._principal.id)
        if user is None:
            raise NotFoundError("User not found.")
        if not self._hasher.verify(user.password_hash, current_password):
            raise ValidationError(
                {"current_password": "Current password is incorrect."}
            )
        self._set_password(user, new_password)
        return user

    def _set_password(self, user: User, new_password: str) -> None:
        if password_error := validate_password(new_password):
            raise ValidationError({"password": password_error})
        user.password_hash = self._hasher.hash(new_password)
        record_event(
            self._session,
            UserPasswordChanged(entity_id=user.id, actor_id=self._principal.id),
        )
        self._session.commit()

    def _validate(self, data: UserInput) -> dict[str, str]:
        errors: dict[str, str] = {}
        if not clean(data.display_name, 120):
            errors["display_name"] = "Display name is required."
        if data.email and "@" not in data.email:
            errors["email"] = "Enter a valid email address."
        try:
            role = Role(data.role)
        except ValueError:
            errors["role"] = "Pick a role."
            return errors
        if data.org_id is None:
            if role is Role.USER:
                errors["org_id"] = "Users must belong to an org."
        else:
            org = self._session.get(Org, data.org_id)
            if org is None or not org.active:
                errors["org_id"] = "Pick an active org."
        return errors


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

    def load_active_user(self, user_id: int) -> User | None:
        """Return the user for a session if the account is still active."""
        user = self._session.get(User, user_id)
        if user is None or not user.active:
            return None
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
    errors = {}
    if username_error := validate_username(username):
        errors["username"] = username_error
    elif session.scalar(select(User.id).where(User.username == username)):
        errors["username"] = "This username is taken."
    if password_error := validate_password(password):
        errors["password"] = password_error
    if not display_name.strip():
        errors["display_name"] = "Display name is required."
    if errors:
        raise ValidationError(errors)
    user = User(
        username=username,
        display_name=clean(display_name, 120),
        password_hash=hasher.hash(password),
        role=Role.ADMIN.value,
    )
    session.add(user)
    session.flush()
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
