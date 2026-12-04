"""Jinja2 environment, shared template context and flash messages."""

from datetime import datetime, timedelta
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
from ithub.domain.policies import can_view_asset
from ithub.domain.requests import RequestStatus, RequestType
from ithub.domain.roles import Permission, Role
from ithub.services.users import principal_for
from ithub.timeutil import utcnow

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

    def asset_visible(asset: Any) -> bool:
        """Whether a link to ``asset`` would open for the viewer (no dead links)."""
        return (
            principal is not None
            and asset is not None
            and can_view_asset(principal, org_id=asset.org_id, owner_id=asset.owner_id)
        )

    def nav_current(*prefixes: str) -> bool:
        path = request.url.path
        return any(
            path == prefix or (prefix != "/" and path.startswith(prefix + "/"))
            for prefix in prefixes
        )

    return {
        "current_user": user,
        "can": can,
        "asset_visible": asset_visible,
        "nav_current": nav_current,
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


def format_dt(value: datetime | None) -> str:
    """Absolute timestamp, e.g. ``2 Dec 2026, 14:05 UTC``."""
    if not value:
        return ""
    return f"{value.day} {value:%b %Y, %H:%M} UTC"


def format_date(value: datetime | None) -> str:
    """Date only, e.g. ``2 Dec 2026``."""
    return f"{value.day} {value:%b %Y}" if value else ""


def relative_age(value: datetime | None, now: datetime | None = None) -> str:
    """Compact age for scanning lists: ``now``, ``12m``, ``5h``, ``3d``, ``6w``."""
    if not value:
        return ""
    seconds = max(0, int(((now or utcnow()) - value).total_seconds()))
    if seconds < 60:
        return "now"
    for unit, size in (("w", 604800), ("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return "now"  # pragma: no cover - loop always returns


def _plural(count: int, unit: str) -> str:
    return f"{count} {unit}" if count == 1 else f"{count} {unit}s"


def relative_age_long(value: datetime | None, now: datetime | None = None) -> str:
    """Spelled-out age for screen readers and tooltips, e.g. ``3 days ago``."""
    if not value:
        return ""
    seconds = max(0, int(((now or utcnow()) - value).total_seconds()))
    for unit, size in (("week", 604800), ("day", 86400), ("hour", 3600)):
        if seconds >= size:
            return f"{_plural(seconds // size, unit)} ago"
    if seconds >= 60:
        return f"{_plural(seconds // 60, 'minute')} ago"
    return "just now"


def format_span(value: timedelta) -> str:
    """A threshold length in words: ``24 hours``, ``7 days``."""
    hours = int(value.total_seconds() // 3600)
    if hours < 48 or hours % 24:
        return _plural(hours, "hour")
    return _plural(hours // 24, "day")


def clock(value: datetime | None) -> str:
    """Time of day for history rows, e.g. ``14:05``."""
    return f"{value:%H:%M}" if value else ""


def day_label(value: datetime, today: datetime | None = None) -> str:
    """``Today``, ``Yesterday`` or a date, for grouping history (UTC days)."""
    days = ((today or utcnow()).date() - value.date()).days
    if days == 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    return format_date(value)


def groupby_day(items: Any) -> list[tuple[str, list[Any]]]:
    """Group history items (newest first) under day headings, keeping order."""
    groups: list[tuple[str, list[Any]]] = []
    for item in items:
        label = day_label(item.when)
        if not groups or groups[-1][0] != label:
            groups.append((label, []))
        groups[-1][1].append(item)
    return groups


def _url_with(request: Request, **params: Any) -> str:
    """Return the current path with query parameters replaced by ``params``."""
    query = dict(request.query_params)
    query.update({key: str(value) for key, value in params.items()})
    return f"{request.url.path}?{urlencode(query)}"


REQUEST_TYPE_ICONS = {
    "new_asset": "package",
    "repair": "wrench",
    "transfer": "arrow-right-left",
    "return": "undo-2",
    "other": "circle-help",
}

templates = Jinja2Templates(directory=TEMPLATES_DIR, context_processors=[_base_context])
templates.env.globals.update(
    P=Permission,
    AssetStatus=AssetStatus,
    RequestStatus=RequestStatus,
    RequestType=RequestType,
    FieldType=FieldType,
    Role=Role,
    REQUEST_TYPE_ICONS=REQUEST_TYPE_ICONS,
    asset_status_label=lambda v: _label(AssetStatus, v),
    request_status_label=lambda v: _label(RequestStatus, v),
    request_type_label=lambda v: _label(RequestType, v),
    field_type_label=lambda v: _label(FieldType, v),
    role_label=lambda v: _label(Role, v),
    url_with=_url_with,
)
templates.env.filters["dt"] = format_dt
templates.env.filters["date"] = format_date
templates.env.filters["ago"] = relative_age
templates.env.filters["clock"] = clock
templates.env.filters["ago_long"] = relative_age_long
templates.env.filters["span"] = format_span
templates.env.filters["groupby_day"] = groupby_day
templates.env.filters["since"] = lambda v: (
    "just now" if relative_age(v) == "now" else f"{relative_age(v)} ago"
)
templates.env.filters["iso"] = lambda v: (
    v.isoformat(timespec="seconds") + "Z" if v else ""
)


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
