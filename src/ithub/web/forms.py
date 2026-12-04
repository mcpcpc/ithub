"""Small helpers for reading HTML form submissions and query strings."""

from typing import Annotated

from fastapi import Depends, Path, Request
from starlette.datastructures import UploadFile

from ithub.domain.metadata import parse_choices

# SQLite stores integers as signed 64-bit; anything larger is never a valid id.
MAX_ID = 2**63 - 1
MAX_PAGE = 100_000

RecordId = Annotated[int, Path(ge=1, le=MAX_ID)]


async def read_form(request: Request) -> dict[str, str]:
    """Return submitted text fields (file uploads are ignored)."""
    form = await request.form()
    return {key: value for key, value in form.items() if isinstance(value, str)}


FormData = Annotated[dict[str, str], Depends(read_form)]

UPLOAD_FIELD = "file"


async def read_upload(request: Request) -> bytes | None:
    """Return the bytes of the file chosen in the ``file`` field, or None.

    The request body limit (see ``BodySizeLimitMiddleware``) caps its size.
    """
    form = await request.form()
    upload = form.get(UPLOAD_FIELD)
    if not isinstance(upload, UploadFile):
        return None
    try:
        return await upload.read() if upload.filename else None
    finally:
        await upload.close()


UploadedFile = Annotated[bytes | None, Depends(read_upload)]


def optional_int(value: str | None) -> int | None:
    """Parse an optional positive id from a form or query value.

    Blanks, non-numbers and values outside the database's integer range all
    become None, so a crafted number can never reach the database.
    """
    if value is None:
        return None
    text = value.strip()
    if not text or not text.isascii() or not text.isdigit() or len(text) > 19:
        return None
    number = int(text)
    return number if 1 <= number <= MAX_ID else None


def int_field(
    errors: dict[str, str], form: dict[str, str], name: str, default: int = 0
) -> int:
    """Parse a whole number form field, recording an error for anything else."""
    text = form.get(name, "").strip()
    if not text:
        return default
    sign, digits = (-1, text[1:]) if text.startswith("-") else (1, text)
    if not digits.isascii() or not digits.isdigit() or len(digits) > 9:
        errors[name] = "Enter a whole number."
        return default
    return sign * int(digits)


def checkbox(form: dict[str, str], name: str) -> bool:
    """Return True when a checkbox named ``name`` was ticked."""
    return form.get(name, "").lower() in {"on", "true", "1", "yes"}


def page_number(value: str | None) -> int:
    """Parse a 1-based page number, defaulting to 1 and capped to a sane maximum."""
    number = optional_int(value)
    return min(number, MAX_PAGE) if number else 1


def choices_from(form: dict[str, str], name: str = "choices") -> tuple[str, ...]:
    """Parse a comma- or newline-separated option list from a form field."""
    return parse_choices(form.get(name, ""))
