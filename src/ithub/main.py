"""Composition root: wires settings, persistence, events and the web UI together.

Run with ``uvicorn ithub.main:create_app --factory``.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from ithub import __version__
from ithub.auth.passwords import Argon2Hasher, PasswordHasher
from ithub.config import Settings
from ithub.db.engine import make_engine, make_session_factory
from ithub.domain.events import DomainEvent
from ithub.events.bus import InProcessEventBus
from ithub.events.handlers import (
    AuditLogHandler,
    LogNotifier,
    NotificationHandler,
    Notifier,
)
from ithub.events.outbox import OutboxDispatcher
from ithub.web.errors import install_error_handlers
from ithub.web.routes import (
    admin_audit,
    admin_fields,
    admin_orgs,
    admin_users,
    assets,
    auth,
    dashboard,
    health,
    locations,
    requests,
)
from ithub.web.templating import STATIC_DIR

logger = logging.getLogger(__name__)

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; "
        "frame-ancestors 'none'; form-action 'self'; base-uri 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
}


async def run_dispatcher(
    dispatcher: OutboxDispatcher, interval: float, stop: asyncio.Event
) -> None:
    """Deliver outbox events every ``interval`` seconds until ``stop`` is set."""
    while not stop.is_set():
        try:
            await asyncio.to_thread(dispatcher.dispatch_pending)
        except Exception:
            logger.exception("Outbox dispatch run failed")
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval)


def create_app(
    settings: Settings | None = None,
    *,
    notifier: Notifier | None = None,
    hasher: PasswordHasher | None = None,
) -> FastAPI:
    """Build the FastAPI application; dependencies can be injected for tests."""
    settings = settings or Settings()
    secret_key = settings.require_secret_key()

    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)
    bus = InProcessEventBus()
    bus.subscribe(DomainEvent, AuditLogHandler(session_factory))
    bus.subscribe(DomainEvent, NotificationHandler(notifier or LogNotifier()))
    dispatcher = OutboxDispatcher(session_factory, bus)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        stop = asyncio.Event()
        task = None
        if settings.dispatcher_enabled:
            task = asyncio.create_task(
                run_dispatcher(dispatcher, settings.dispatch_interval, stop)
            )
        try:
            yield
        finally:
            stop.set()
            if task is not None:
                await task
            engine.dispose()

    app = FastAPI(
        title="ITHub",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.bus = bus
    app.state.dispatcher = dispatcher
    app.state.hasher = hasher or Argon2Hasher()

    @app.middleware("http")
    async def security_headers(request: Request, call_next) -> Response:
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    app.add_middleware(
        SessionMiddleware,
        secret_key=secret_key,
        session_cookie="ithub_session",
        max_age=settings.session_max_age,
        same_site="lax",
        https_only=settings.cookie_secure,
    )
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    for module in (
        health,
        auth,
        dashboard,
        assets,
        requests,
        locations,
        admin_orgs,
        admin_fields,
        admin_users,
        admin_audit,
    ):
        app.include_router(module.router)
    install_error_handlers(app)
    return app
