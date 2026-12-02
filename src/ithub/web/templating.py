"""Jinja2 environment, shared template context and flash messages."""

import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from ithub import __version__
from ithub.auth.csrf import CSRF_FORM_FIELD, csrf_token
from ithub.domain.assets import AssetStatus
from ithub.domain.metadata import FieldType
from ithub.domain.requests import RequestStatus, RequestType
from ithub.domain.roles import Permission, Role
from ithub.services.users import principal_for

WEB_DIR = Path(__file__).parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"
FLASH_SESSION_KEY = "flash"


def flash(request: Request, message: str, category: str = "success") -> None:
    """Queue a one-time message shown on the next full page render.

    The list is reassigned (not mutated in place) so the session middleware
    sees the change and re-sends the cookie.
    """
    flashes = list(request.session.get(FLASH_SESSION_KEY, []))
    flashes.append([category, message])
    request.session[FLASH_SESSION_KEY] = flashes


def _base_context(request: Request) -> dict[str, Any]:
    user = getattr(request.state, "user", None)
    principal = principal_for(user) if user is not None else None

    def can(permission: Permission) -> bool:
        return principal is not None and principal.can(permission)

    def pop_flashes() -> list[list[str]]:
        return request.session.pop(FLASH_SESSION_KEY, [])

    return {
        "current_user": user,
        "can": can,
        "csrf_token": csrf_token(request.session),
        "csrf_field": CSRF_FORM_FIELD,
        "pop_flashes": pop_flashes,
        "app_version": __version__,
    }


def _label(enum_class: type, value: str | None) -> str:
    """Return the label of ``value`` in ``enum_class``, or the raw value."""
    if value is None:
        return ""
    try:
        return enum_class(value).label
    except ValueError:
        return value


def _format_dt(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M UTC") if value else ""


def _humanize_event(event_type: str) -> str:
    """Turn ``AssetUpdated`` into ``Asset updated``."""
    words = re.findall(r"[A-Z][a-z]*", event_type)
    return (
        " ".join([words[0], *(w.lower() for w in words[1:])]) if words else event_type
    )


def _url_with(request: Request, **params: Any) -> str:
    """Return the current path with query parameters replaced by ``params``."""
    query = dict(request.query_params)
    query.update({key: str(value) for key, value in params.items()})
    return f"{request.url.path}?{urlencode(query)}"


templates = Jinja2Templates(directory=TEMPLATES_DIR, context_processors=[_base_context])
templates.env.globals.update(
    P=Permission,
    AssetStatus=AssetStatus,
    RequestStatus=RequestStatus,
    RequestType=RequestType,
    FieldType=FieldType,
    Role=Role,
    asset_status_label=lambda v: _label(AssetStatus, v),
    request_status_label=lambda v: _label(RequestStatus, v),
    request_type_label=lambda v: _label(RequestType, v),
    field_type_label=lambda v: _label(FieldType, v),
    role_label=lambda v: _label(Role, v),
    url_with=_url_with,
)
templates.env.filters["dt"] = _format_dt
templates.env.filters["humanize_event"] = _humanize_event


def render(
    request: Request,
    template: str,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
) -> HTMLResponse:
    """Render ``template`` with the shared context."""
    return templates.TemplateResponse(
        request, template, context or {}, status_code=status_code
    )


def is_htmx(request: Request) -> bool:
    """Return True for requests issued by HTMX."""
    return request.headers.get("hx-request") == "true"
