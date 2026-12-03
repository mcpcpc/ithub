"""Validation rules for user accounts and passwords."""

import re

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 256
_USERNAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")


def normalize_username(raw: str) -> str:
    """Return the canonical (trimmed, lowercase) form of a username."""
    return raw.strip().lower()


def validate_username(username: str) -> str | None:
    """Return an error when ``username`` is not acceptable, else None."""
    if not _USERNAME_PATTERN.match(username):
        return "Use 2-64 lowercase letters, digits, dots, dashes or underscores."
    return None


def validate_password(password: str) -> str | None:
    """Return an error when ``password`` breaks the password policy, else None."""
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Passwords must be at least {MIN_PASSWORD_LENGTH} characters."
    if len(password) > MAX_PASSWORD_LENGTH:
        return f"Passwords must be at most {MAX_PASSWORD_LENGTH} characters."
    if not password.strip():
        return "Passwords cannot be blank."
    return None
