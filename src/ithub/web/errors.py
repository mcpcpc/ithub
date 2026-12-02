"""Exception handlers that turn service and auth errors into HTML responses."""

from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from ithub.auth.dependencies import LoginRequiredError
from ithub.services.common import ConflictError, NotFoundError, PermissionDeniedError
from ithub.web.templating import is_htmx, render

_TITLES = {
    400: "Bad request",
    403: "Access denied",
    404: "Not found",
    405: "Method not allowed",
    409: "Edit conflict",
}


def _error_page(request: Request, status_code: int, message: str) -> Response:
    title = _TITLES.get(status_code, "Something went wrong")
    return render(
        request,
        "error.html",
        {"status_code": status_code, "title": title, "message": message},
        status_code=status_code,
    )


async def _login_required(request: Request, _exc: Exception) -> Response:
    if is_htmx(request):
        return Response(status_code=401, headers={"HX-Redirect": "/login"})
    target = request.url.path
    if request.url.query:
        target += f"?{request.url.query}"
    return RedirectResponse(f"/login?next={quote(target, safe='')}", status_code=303)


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


def install_error_handlers(app: FastAPI) -> None:
    """Register every HTML error handler on ``app``."""
    app.add_exception_handler(LoginRequiredError, _login_required)
    app.add_exception_handler(PermissionDeniedError, _permission_denied)
    app.add_exception_handler(NotFoundError, _not_found)
    app.add_exception_handler(ConflictError, _conflict)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
