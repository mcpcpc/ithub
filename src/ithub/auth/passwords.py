"""Password hashing behind a small interface so the algorithm can be swapped."""

import hashlib
from typing import Protocol

from argon2 import PasswordHasher as _Argon2
from argon2.exceptions import InvalidHashError, VerificationError


class PasswordHasher(Protocol):
    """Hashes and verifies passwords."""

    def hash(self, password: str) -> str:
        """Return a salted hash of ``password``."""

    def verify(self, password_hash: str, password: str) -> bool:
        """Return True when ``password`` matches ``password_hash``."""

    def needs_rehash(self, password_hash: str) -> bool:
        """Return True when ``password_hash`` uses outdated parameters."""


class Argon2Hasher:
    """Argon2id hasher using argon2-cffi's recommended parameters."""

    def __init__(self, hasher: _Argon2 | None = None) -> None:
        self._hasher = hasher or _Argon2()

    def hash(self, password: str) -> str:
        """Return an Argon2id hash of ``password``."""
        return self._hasher.hash(password)

    def verify(self, password_hash: str, password: str) -> bool:
        """Return True when ``password`` matches; malformed hashes never match."""
        try:
            return self._hasher.verify(password_hash, password)
        except (VerificationError, InvalidHashError):
            return False

    def needs_rehash(self, password_hash: str) -> bool:
        """Return True when the hash should be upgraded to current parameters."""
        try:
            return self._hasher.check_needs_rehash(password_hash)
        except InvalidHashError:
            return True


def session_fingerprint(password_hash: str) -> str:
    """Derive a short session value that changes whenever the password changes."""
    return hashlib.sha256(password_hash.encode()).hexdigest()[:16]
