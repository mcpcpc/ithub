"""Composition root: wires settings, persistence, events and the web UI together.

Run with ``uvicorn ithub.main:create_app --factory``.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from functools import partial

from fastapi import FastAPI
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
from ithub.integrations.graph import HttpGraphClient, tls_context, urllib_transport
from ithub.services.intune import (
    GraphClientFactory,
    IntuneSync,
    scheduled_sync_if_due,
)
from ithub.web.errors import install_error_handlers
from ithub.web.routes import (
    admin_audit,
    admin_fields,
    admin_intune,
    admin_orgs,
    admin_users,
    assets,
    auth,
    dashboard,
    fleet,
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


INTUNE_SCHEDULER_POLL = 60.0


async def run_intune_scheduler(
    sync: IntuneSync,
    session_factory,
    interval: timedelta,
    stop: asyncio.Event,
    poll: float = INTUNE_SCHEDULER_POLL,
) -> None:
    """Start a scheduled Intune sync whenever one is due, until ``stop`` is set."""
    while not stop.is_set():
        try:
            await asyncio.to_thread(
                scheduled_sync_if_due, sync, session_factory, interval=interval
            )
        except Exception:
            logger.exception("Scheduled Intune sync failed")
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=poll)


def default_graph_client_factory(settings: Settings) -> GraphClientFactory | None:
    """Return a factory for the real Graph client, or None when not configured."""
    if not settings.graph_configured:
        return None
    secret = settings.graph_client_secret
    # Built once, so a bad ITHUB_CA_FILE stops startup instead of every sync.
    transport = partial(urllib_transport, context=tls_context(settings.ca_file))

    def factory() -> HttpGraphClient:
        return HttpGraphClient(
            settings.graph_tenant_id,
            settings.graph_client_id,
            secret.get_secret_value() if secret is not None else "",
            transport=transport,
        )

    return factory


def create_app(
    settings: Settings | None = None,
    *,
    notifier: Notifier | None = None,
    hasher: PasswordHasher | None = None,
    graph_client_factory: GraphClientFactory | None = None,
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
    client_factory = graph_client_factory or default_graph_client_factory(settings)
    intune_sync = (
        IntuneSync(session_factory, client_factory)
        if client_factory is not None
        else None
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        configure_app_logging()
        stop = asyncio.Event()
        tasks = []
        if settings.dispatcher_enabled:
            tasks.append(
                asyncio.create_task(
                    run_dispatcher(dispatcher, settings.dispatch_interval, stop)
                )
            )
        if intune_sync is not None and settings.intune_sync_enabled:
            interval = timedelta(hours=settings.intune_sync_interval_hours)
            tasks.append(
                asyncio.create_task(
                    run_intune_scheduler(intune_sync, session_factory, interval, stop)
                )
            )
        try:
            yield
        finally:
            stop.set()
            for task in tasks:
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
    app.state.graph_client_factory = client_factory
    app.state.intune_sync = intune_sync
    app.state.hasher = hasher or Argon2Hasher()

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
        fleet,
        assets,
        requests,
        locations,
        admin_orgs,
        admin_fields,
        admin_users,
        admin_audit,
        admin_intune,
    ):
        app.include_router(module.router)
    install_error_handlers(app)
    return app
