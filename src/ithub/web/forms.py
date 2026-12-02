"""Small helpers for reading HTML form submissions."""

from typing import Annotated

from fastapi import Depends, Request

from ithub.domain.metadata import parse_choices


async def read_form(request: Request) -> dict[str, str]:
    """Return submitted text fields (file uploads are ignored)."""
    form = await request.form()
    return {key: value for key, value in form.items() if isinstance(value, str)}


FormData = Annotated[dict[str, str], Depends(read_form)]


def optional_int(value: str | None) -> int | None:
    """Parse an optional integer from a form or query value; blanks become None."""
    if value is None or not value.strip():
        return None
    try:
        return int(value)
    except ValueError:
        return None


def checkbox(form: dict[str, str], name: str) -> bool:
    """Return True when a checkbox named ``name`` was ticked."""
    return form.get(name, "").lower() in {"on", "true", "1", "yes"}


def page_number(value: str | None) -> int:
    """Parse a 1-based page number, defaulting to 1."""
    number = optional_int(value)
    return number if number and number > 0 else 1


def choices_from(form: dict[str, str], name: str = "choices") -> tuple[str, ...]:
    """Parse a comma- or newline-separated option list from a form field."""
    return parse_choices(form.get(name, ""))
