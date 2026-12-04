"""Composition root: wires settings, persistence, events and the web UI together.

Run with ``uvicorn ithub.main:create_app --factory``.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from ithub import __version__
from ithub.auth.passwords import Argon2Hasher, PasswordHasher
from ithub.config import Settings
from ithub.db.engine import make_engine, make_session_factory
from ithub.domain.connectivity import Thresholds
from ithub.domain.events import DomainEvent
from ithub.events.bus import InProcessEventBus
from ithub.events.handlers import (
    AuditLogHandler,
    LogNotifier,
    NotificationHandler,
    Notifier,
)
from ithub.events.outbox import OutboxDispatcher
from ithub.integrations.graph import GraphClient
from ithub.services.connectivity import CachedDeviceSource, DeviceSource
from ithub.web.errors import install_error_handlers
from ithub.web.routes import (
    admin_audit,
    admin_fields,
    admin_orgs,
    admin_users,
    assets,
    auth,
    connectivity,
    dashboard,
    health,
    locations,
    requests,
    search,
)
from ithub.web.security import BodySizeLimitMiddleware, SecurityHeadersMiddleware
from ithub.web.templating import STATIC_DIR

logger = logging.getLogger(__name__)


def configure_app_logging() -> None:
    """Send ``ithub.*`` INFO logs (notifications, dispatch) to stderr once.

    Uvicorn only configures its own loggers, so without this the default
    LogNotifier's messages would be dropped.
    """
    app_logger = logging.getLogger("ithub")
    if app_logger.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s %(message)s"))
    app_logger.addHandler(handler)
    app_logger.setLevel(logging.INFO)
    app_logger.propagate = False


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


def intune_device_source(settings: Settings) -> DeviceSource | None:
    """Return the cached Graph device source, or None when Intune isn't set up."""
    if not settings.graph_configured:
        return None
    secret = settings.graph_client_secret
    client = GraphClient(
        settings.graph_tenant_id.strip(),
        settings.graph_client_id.strip(),
        secret.get_secret_value() if secret else "",
    )
    return CachedDeviceSource(
        client.read_groups, ttl=timedelta(seconds=settings.intune_cache_seconds)
    )


def create_app(
    settings: Settings | None = None,
    *,
    notifier: Notifier | None = None,
    hasher: PasswordHasher | None = None,
    device_source: DeviceSource | None = None,
) -> FastAPI:
    """Build the FastAPI application; dependencies can be injected for tests."""
    settings = settings or Settings()
    secret_key = settings.require_secret_key()
    if device_source is None:
        device_source = intune_device_source(settings)

    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)
    bus = InProcessEventBus()
    bus.subscribe(DomainEvent, AuditLogHandler(session_factory))
    bus.subscribe(DomainEvent, NotificationHandler(notifier or LogNotifier()))
    dispatcher = OutboxDispatcher(session_factory, bus)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        configure_app_logging()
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
    app.state.device_source = device_source
    app.state.connectivity_thresholds = Thresholds(
        fresh=timedelta(hours=settings.intune_fresh_hours),
        stale=timedelta(days=settings.intune_stale_days),
    )

    # Added last = outermost: the size limit runs first, headers wrap everything.
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret_key,
        session_cookie="ithub_session",
        max_age=settings.session_max_age,
        same_site="lax",
        https_only=settings.cookie_secure,
    )
    app.add_middleware(SecurityHeadersMiddleware, https_only=settings.cookie_secure)
    app.add_middleware(BodySizeLimitMiddleware)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    for module in (
        health,
        auth,
        search,
        dashboard,
        connectivity,  # before assets, whose /assets/{id} would claim it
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
