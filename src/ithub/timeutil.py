"""Time helpers. All timestamps are stored as naive UTC."""

from datetime import UTC, datetime


def utcnow() -> datetime:
    """Return the current UTC time as a naive datetime (SQLite-friendly)."""
    return datetime.now(UTC).replace(tzinfo=None)
