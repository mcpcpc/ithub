"""Fakes, seed helpers and a CSRF-aware test browser.

Every database is in-memory SQLite created per test; nothing touches disk,
the network or external services.
"""

import re
import unittest
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from ithub.config import Settings
from ithub.db.engine import make_engine, make_session_factory
from ithub.db.models import Asset, Base, Location, MetadataField, Org, User
from ithub.domain.roles import Role
from ithub.events.handlers import Notification
from ithub.main import create_app
from ithub.services.users import principal_for

TEST_SECRET = "unit-test-secret-key-0123456789"
DEFAULT_PASSWORD = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


class FakeHasher:
    """Deterministic, fast stand-in for Argon2 (tests only)."""

    def hash(self, password: str) -> str:
        """Return a reversible fake hash."""
        return f"fake${password}"

    def verify(self, password_hash: str, password: str) -> bool:
        """Return True when the fake hash matches."""
        return password_hash == f"fake${password}"

    def needs_rehash(self, password_hash: str) -> bool:
        """Report legacy hashes as needing an upgrade."""
        return not password_hash.startswith("fake$")


class RecordingNotifier:
    """Collects notifications instead of sending them."""

    def __init__(self) -> None:
        self.sent: list[Notification] = []

    def send(self, notification: Notification) -> None:
        """Record ``notification``."""
        self.sent.append(notification)


def make_settings(**overrides: Any) -> Settings:
    """Settings for an isolated in-memory app with the background dispatcher off."""
    values: dict[str, Any] = {
        "database_url": "sqlite://",
        "secret_key": TEST_SECRET,
        "dispatcher_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


def make_db():
    """Return ``(engine, session_factory)`` for a fresh in-memory schema."""
    engine = make_engine("sqlite://")
    Base.metadata.create_all(engine)
    return engine, make_session_factory(engine)


# Seed helpers (write rows directly, bypassing services) ---------------------


def add_org(
    session: Session, name: str = "Org A", code: str = "ORGA", active: bool = True
) -> Org:
    """Insert an org."""
    org = Org(name=name, code=code, active=active)
    session.add(org)
    session.commit()
    return org


def add_location(
    session: Session,
    name: str = "HQ Room 101",
    active: bool = True,
    org: Org | None = None,
) -> Location:
    """Insert a location; without ``org`` it is shared by every org."""
    location = Location(
        name=name,
        site="HQ",
        building="Main",
        room="101",
        active=active,
        org_id=org.id if org else None,
    )
    session.add(location)
    session.commit()
    return location


def add_user(
    session: Session,
    username: str,
    role: Role,
    org: Org | None = None,
    *,
    password: str = DEFAULT_PASSWORD,
    active: bool = True,
) -> User:
    """Insert a user with a fake-hashed password and example.test email."""
    user = User(
        username=username,
        display_name=f"Test {username}",
        email=f"{username}@example.test",
        password_hash=FakeHasher().hash(password),
        role=role.value,
        org_id=org.id if org else None,
        active=active,
    )
    session.add(user)
    session.commit()
    return user


def add_field(
    session: Session,
    key: str,
    field_type: str = "text",
    *,
    label: str | None = None,
    required: bool = False,
    choices: list[str] | None = None,
    active: bool = True,
    sort_order: int = 0,
) -> MetadataField:
    """Insert a custom field definition."""
    field = MetadataField(
        key=key,
        label=label or key.replace("_", " ").title(),
        field_type=field_type,
        required=required,
        choices=choices or [],
        active=active,
        sort_order=sort_order,
    )
    session.add(field)
    session.commit()
    return field


def add_asset(
    session: Session,
    tag: str,
    org: Org,
    location: Location,
    *,
    owner: User | None = None,
    status: str = "deployed",
    custom: dict | None = None,
    name: str = "Laptop",
) -> Asset:
    """Insert an asset."""
    asset = Asset(
        asset_tag=tag,
        name=name,
        status=status,
        org_id=org.id,
        location_id=location.id,
        owner_id=owner.id if owner else None,
        custom_fields=custom or {},
    )
    session.add(asset)
    session.commit()
    return asset


class World:
    """A small standard dataset: two orgs, one shared location, one user per role.

    The manager belongs to Org A.
    """

    def __init__(self, session: Session) -> None:
        self.org_a = add_org(session, "Org A", "ORGA")
        self.org_b = add_org(session, "Org B", "ORGB")
        self.location = add_location(session)
        self.admin = add_user(session, "admin1", Role.ADMIN)
        self.manager = add_user(session, "tech1", Role.MANAGER, self.org_a)
        self.user_a = add_user(session, "user1", Role.USER, self.org_a)
        self.user_b = add_user(session, "user2", Role.USER, self.org_b)

    def principal(self, user: User):
        """Return the principal for ``user``."""
        return principal_for(user)


class DbTestCase(unittest.TestCase):
    """Service-level tests with a fresh in-memory database and seeded world."""

    def setUp(self) -> None:
        self.engine, self.session_factory = make_db()
        self.session = self.session_factory()
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.session.close)
        self.world = World(self.session)


class Browser:
    """TestClient wrapper that tracks and submits CSRF tokens like a real form."""

    def __init__(self, app) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.token: str | None = None

    def _capture(self, response) -> None:
        match = CSRF_RE.search(response.text)
        if match:
            self.token = match.group(1)

    def get(self, url: str, **kwargs):
        """GET ``url`` and remember any CSRF token on the page."""
        response = self.client.get(url, **kwargs)
        self._capture(response)
        return response

    def post(self, url: str, data: dict | None = None, *, csrf: bool = True, **kwargs):
        """POST form ``data`` with the current CSRF token unless ``csrf`` is False."""
        payload = dict(data or {})
        if csrf:
            if self.token is None:
                self.get("/login")
                if self.token is None:
                    self.get("/")
            payload.setdefault("csrf_token", self.token)
        response = self.client.post(url, data=payload, **kwargs)
        self._capture(response)
        return response

    def login(self, username: str, password: str = DEFAULT_PASSWORD):
        """Sign in; the token rotates, so the next post fetches a fresh one."""
        self.get("/login")
        response = self.post("/login", {"username": username, "password": password})
        self.token = None
        if response.status_code == 303:
            self.get("/")
        return response


class AppTestCase(unittest.TestCase):
    """Web-level tests against a fully wired app on in-memory SQLite."""

    def setUp(self) -> None:
        self.notifier = RecordingNotifier()
        self.app = create_app(
            make_settings(), notifier=self.notifier, hasher=FakeHasher()
        )
        Base.metadata.create_all(self.app.state.engine)
        self.addCleanup(self.app.state.engine.dispose)
        self.session = self.app.state.session_factory()
        self.addCleanup(self.session.close)
        self.world = World(self.session)

    def browser(self, username: str | None = None) -> Browser:
        """Return a browser, signed in as ``username`` when given."""
        browser = Browser(self.app)
        if username:
            response = browser.login(username)
            self.assertEqual(response.status_code, 303, f"login failed for {username}")
        return browser

    def dispatch(self) -> int:
        """Deliver pending outbox events synchronously."""
        return self.app.state.dispatcher.dispatch_pending()
