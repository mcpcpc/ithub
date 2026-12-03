"""Exception handlers that turn service and auth errors into HTML responses."""

import logging
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from ithub.auth.dependencies import LoginRequiredError
from ithub.services.common import ConflictError, NotFoundError, PermissionDeniedError
from ithub.web.security import security_headers
from ithub.web.templating import is_htmx, render

logger = logging.getLogger(__name__)

_TITLES = {
    400: "Bad request",
    403: "Access denied",
    404: "Not found",
    405: "Method not allowed",
    409: "This changed while you were working",
    413: "Request too large",
}


def _error_page(request: Request, status_code: int, message: str) -> Response:
    title = _TITLES.get(status_code, "Something went wrong")
    return render(
        request,
        "error.html",
        {"status_code": status_code, "title": title, "message": message},
        status_code=status_code,
    )


def _return_path(request: Request) -> str:
    """Where to return after sign-in: this page, or a form post's referring page."""
    if request.method in {"GET", "HEAD"}:
        target = request.url.path
        if request.url.query:
            target += f"?{request.url.query}"
        return target
    referer = urlsplit(request.headers.get("referer", ""))
    if referer.netloc == request.url.netloc and referer.path.startswith("/"):
        return referer.path + (f"?{referer.query}" if referer.query else "")
    return "/"


async def _login_required(request: Request, _exc: Exception) -> Response:
    if is_htmx(request):
        return Response(status_code=401, headers={"HX-Redirect": "/login"})
    target = quote(_return_path(request), safe="")
    return RedirectResponse(f"/login?next={target}", status_code=303)


async def _permission_denied(request: Request, _exc: Exception) -> Response:
    return _error_page(request, 403, "Your role does not allow this action.")


async def _not_found(request: Request, exc: Exception) -> Response:
    return _error_page(request, 404, str(exc) or "That page does not exist.")


async def _conflict(request: Request, exc: Exception) -> Response:
    return _error_page(request, 409, str(exc))


async def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
    message = exc.detail if isinstance(exc.detail, str) else "Request failed."
    if exc.status_code == 404:
        message = "That page does not exist."
    return _error_page(request, exc.status_code, message)


async def _validation_error(request: Request, _exc: Exception) -> Response:
    return _error_page(request, 400, "The request had invalid parameters.")


async def _server_error(request: Request, exc: Exception) -> Response:
    """Last-resort 500 page; it carries the security headers itself because it is
    rendered outside the middleware that normally adds them."""
    logger.error(
        "Unhandled %s on %s %s", type(exc).__name__, request.method, request.url.path
    )
    https_only = request.app.state.settings.cookie_secure
    body = (
        "<!doctype html><html lang=en><meta charset=utf-8>"
        "<title>Something went wrong</title>"
        "<p>Something went wrong on our side. Try again, "
        "or go back to <a href=/>ITHub</a>.</p>"
    )
    return HTMLResponse(
        body,
        status_code=500,
        headers=security_headers(request.url.path, https_only=https_only),
    )


def install_error_handlers(app: FastAPI) -> None:
    """Register every HTML error handler on ``app``."""
    app.add_exception_handler(LoginRequiredError, _login_required)
    app.add_exception_handler(PermissionDeniedError, _permission_denied)
    app.add_exception_handler(NotFoundError, _not_found)
    app.add_exception_handler(ConflictError, _conflict)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(Exception, _server_error)
