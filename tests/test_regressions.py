"""Regression tests for QA findings and the redesign's new behaviour."""

import io
import logging
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm.attributes import set_committed_value

from ithub import cli
from ithub.config import Settings
from ithub.db.models import AssetRequest, AuditLogEntry, UserSession
from ithub.domain.metadata import (
    FieldDefinition,
    FieldType,
    MetadataValidationError,
    normalize_mac,
    parse_choices,
    slugify_key,
    validate_values,
)
from ithub.domain.roles import Principal, Role
from ithub.events.bus import InProcessEventBus
from ithub.events.handlers import AuditLogHandler
from ithub.events.outbox import OutboxDispatcher
from ithub.main import configure_app_logging
from ithub.services.assets import AssetFilters, AssetInput, AssetService
from ithub.services.audit import entity_labels, reference_labels
from ithub.services.common import ConflictError, ValidationError
from ithub.services.metadata_fields import MetadataFieldService
from ithub.services.orgs import OrgService
from ithub.services.requests import RequestInput, RequestService
from ithub.services.sessions import SessionStore, hash_token
from ithub.services.users import UserInput, UserService
from ithub.timeutil import utcnow
from ithub.web.forms import MAX_PAGE, int_field, optional_int, page_number
from ithub.web.presenters import format_value, present_history
from ithub.web.templating import format_date, format_dt, relative_age
from tests.fixtures.support import (
    DEFAULT_PASSWORD,
    AppTestCase,
    DbTestCase,
    FakeHasher,
    add_asset,
    add_field,
    add_location,
)

HUGE = "99999999999999999999"


# --- Sessions ---------------------------------------------------------------


class SessionTests(AppTestCase):
    def test_logout_invalidates_a_copied_cookie(self):
        browser = self.browser("user1")
        stolen = dict(browser.client.cookies)
        self.assertEqual(browser.post("/logout").status_code, 303)
        thief = TestClient(self.app, follow_redirects=False, cookies=stolen)
        self.assertEqual(thief.get("/").status_code, 303)

    def test_password_change_keeps_this_session_and_ends_others(self):
        phone = self.browser("user1")
        laptop = self.browser("user1")
        laptop.get("/account/password")
        response = laptop.post(
            "/account/password",
            {
                "current_password": DEFAULT_PASSWORD,
                "password": "a brand new password",
                "password_confirm": "a brand new password",
            },
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(laptop.get("/").status_code, 200)
        self.assertEqual(phone.get("/").status_code, 303)

    def test_admin_resetting_own_password_stays_signed_in(self):
        admin = self.browser("admin1")
        admin.get(f"/admin/users/{self.world.admin.id}/edit")
        response = admin.post(
            f"/admin/users/{self.world.admin.id}/password",
            {"password": "another long password"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(admin.get("/").status_code, 200)

    def test_deactivation_ends_sessions_and_releases_requests(self):
        tech = self.browser("tech1")
        user = self.browser("user1")
        user.post(
            "/requests/new", {"request_type": "new_asset", "title": "Need a dock"}
        )
        ticket = self.session.scalar(select(AssetRequest))
        tech.post(f"/requests/{ticket.id}/assign", {"assignee_id": "me"})
        admin = self.browser("admin1")
        admin.post(f"/admin/users/{self.world.manager.id}/active", {})
        self.assertEqual(tech.get("/").status_code, 303)
        self.session.refresh(ticket)
        self.assertIsNone(ticket.assignee_id)

    def test_session_store_expiry_and_revocation(self):
        store = SessionStore(self.session, max_age_seconds=60)
        token = store.issue(self.world.user_a)
        self.assertEqual(store.resolve(token), self.world.user_a)
        self.assertIsNone(store.resolve("not-a-token"))
        row = self.session.scalar(
            select(UserSession).where(UserSession.token_hash == hash_token(token))
        )
        row.created_at = utcnow() - timedelta(minutes=5)
        self.session.commit()
        self.assertIsNone(store.resolve(token))
        fresh = store.issue(self.world.user_a)
        store.revoke(fresh)
        self.assertIsNone(store.resolve(fresh))


# --- Header search, queue and requests --------------------------------------


class SearchAndQueueTests(AppTestCase):
    def setUp(self):
        super().setUp()
        add_field(self.session, "mac", "mac_address")
        add_field(self.session, "serial", "text")
        self.asset = add_asset(
            self.session,
            "FIN-LAP-1",
            self.world.org_a,
            self.world.location,
            custom={"mac": "AA:BB:CC:DD:EE:01", "serial": "SN-777"},
        )
        self.hidden = add_asset(
            self.session, "ENG-LAP-9", self.world.org_b, self.world.location
        )

    def test_exact_matches_open_the_record(self):
        tech = self.browser("tech1")
        for q in ("fin-lap-1", "aabb.ccdd.ee01", "sn-777"):
            with self.subTest(q=q):
                response = tech.get(f"/search?q={q}")
                self.assertEqual(
                    response.headers["location"], f"/assets/{self.asset.id}"
                )
        self.assertEqual(tech.get("/search?q=lap").headers["location"], "/assets?q=lap")
        self.assertEqual(tech.get("/search?q=").headers["location"], "/assets")

    def test_request_numbers_and_scope(self):
        user = self.browser("user1")
        user.post(
            "/requests/new", {"request_type": "other", "title": "Badge reader beeps"}
        )
        ticket = self.session.scalar(select(AssetRequest))
        self.assertEqual(
            user.get(f"/search?q=%23{ticket.id}").headers["location"],
            f"/requests/{ticket.id}",
        )
        # Another org's tag never jumps to the record.
        self.assertEqual(
            user.get("/search?q=ENG-LAP-9").headers["location"], "/assets?q=ENG-LAP-9"
        )
        other = self.browser("user2")
        self.assertTrue(
            other.get(f"/search?q=%23{ticket.id}")
            .headers["location"]
            .startswith("/assets")
        )

    def test_queue_home_take_it_and_views(self):
        self.browser("user1").post(
            "/requests/new", {"request_type": "new_asset", "title": "Second monitor"}
        )
        ticket = self.session.scalar(select(AssetRequest))
        tech = self.browser("tech1")
        home = tech.get("/")
        self.assertIn("Queue", home.text)
        self.assertIn("Take it", home.text)
        response = tech.post(
            f"/requests/{ticket.id}/assign",
            {"assignee_id": "me", "next": "/?view=unassigned"},
        )
        self.assertEqual(response.headers["location"], "/?view=unassigned")
        self.assertIn(f"You took #{ticket.id}", tech.get("/?view=mine").text)
        self.assertIn(
            "Every open request has an owner", tech.get("/?view=unassigned").text
        )
        self.assertEqual(tech.get("/?view=bogus").status_code, 200)
        unsafe = tech.post(
            f"/requests/{ticket.id}/assign",
            {"assignee_id": "me", "next": "//evil.example"},
        )
        self.assertEqual(unsafe.headers["location"], "/")

    def test_employee_home_and_request_search(self):
        user = self.browser("user1")
        self.assertIn("Your equipment", user.get("/").text)
        user.post(
            "/requests/new", {"request_type": "other", "title": "Projector flickers"}
        )
        found = user.get(
            "/requests?q=projector",
            headers={"HX-Request": "true", "HX-Target": "request-results"},
        )
        self.assertIn("Projector flickers", found.text)
        self.assertNotIn("<html", found.text)
        self.assertNotIn("Projector", user.get("/requests?q=printer").text)

    def test_bad_assignee_and_unchanged_assignment(self):
        self.browser("user1").post(
            "/requests/new", {"request_type": "other", "title": "Thing"}
        )
        ticket = self.session.scalar(select(AssetRequest))
        tech = self.browser("tech1")
        self.assertEqual(
            tech.post(
                f"/requests/{ticket.id}/assign", {"assignee_id": "abc"}
            ).status_code,
            422,
        )
        tech.post(f"/requests/{ticket.id}/assign", {"assignee_id": ""})
        self.assertNotIn("Assignment", tech.get(f"/requests/{ticket.id}").text)
        bad_status = tech.post(f"/requests/{ticket.id}/status", {"status": "bogus"})
        self.assertIn("Pick a valid status.", bad_status.text)

    def test_comment_text_survives_validation_error_and_bumps_updated(self):
        user = self.browser("user1")
        user.post("/requests/new", {"request_type": "other", "title": "Thing"})
        ticket = self.session.scalar(select(AssetRequest))
        before = ticket.updated_at
        response = user.post(f"/requests/{ticket.id}/comments", {"body": "x" * 5001})
        self.assertEqual(response.status_code, 422)
        self.assertIn("x" * 50, response.text)
        user.post(f"/requests/{ticket.id}/comments", {"body": "Any news?"})
        self.session.refresh(ticket)
        self.assertGreaterEqual(ticket.updated_at, before)

    def test_moved_asset_tag_is_not_a_dead_link(self):
        user = self.browser("user1")
        user.post(
            "/requests/new",
            {"request_type": "repair", "title": "Broken", "asset_tag": "FIN-LAP-1"},
        )
        ticket = self.session.scalar(select(AssetRequest))
        self.asset.org_id = self.world.org_b.id
        self.session.commit()
        page = user.get(f"/requests/{ticket.id}").text
        self.assertIn("FIN-LAP-1", page)
        self.assertNotIn(f'href="/assets/{self.asset.id}"', page)


# --- HTTP hardening ---------------------------------------------------------


class HardeningTests(AppTestCase):
    def test_oversized_numbers_never_500(self):
        browser = self.browser("tech1")
        for url in (f"/assets/{HUGE}", f"/requests/{HUGE}", f"/admin/orgs/{HUGE}/edit"):
            with self.subTest(url=url):
                self.assertIn(browser.get(url).status_code, (400, 403, 404))
        self.assertEqual(
            browser.get(f"/assets?page={HUGE}&org_id={HUGE}").status_code, 200
        )
        response = browser.post(
            "/assets/new",
            {
                "asset_tag": "X-1",
                "status": "deployed",
                "org_id": HUGE,
                "location_id": HUGE,
            },
        )
        self.assertEqual(response.status_code, 422)

    def test_headers_cache_and_hsts(self):
        page = self.browser().get("/login")
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertIn("camera=()", page.headers["permissions-policy"])
        self.assertNotIn("strict-transport-security", page.headers)
        self.assertNotIn(
            "no-store",
            self.browser().get("/static/app.css").headers.get("cache-control", ""),
        )

    def test_hsts_when_secure_cookies(self):
        from ithub.main import create_app
        from tests.fixtures.support import make_settings

        app = create_app(make_settings(cookie_secure=True), hasher=FakeHasher())
        self.addCleanup(app.state.engine.dispose)
        response = TestClient(app).get("/healthz")
        self.assertIn("max-age", response.headers["strict-transport-security"])

    def test_body_size_limit(self):
        browser = self.browser("user1")
        response = browser.client.post(
            "/requests/new",
            content=b"x" * 1_000_001,
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(response.status_code, 413)

    def test_unexpected_errors_render_safe_500_with_headers(self):
        browser = self.browser("tech1")
        client = TestClient(
            self.app,
            raise_server_exceptions=False,
            cookies=dict(browser.client.cookies),
        )
        with (
            mock.patch(
                "ithub.services.assets.AssetService.search",
                side_effect=RuntimeError("boom"),
            ),
            self.assertLogs("ithub.web.errors", "ERROR"),
        ):
            response = client.get("/assets")
        self.assertEqual(response.status_code, 500)
        self.assertIn("default-src 'self'", response.headers["content-security-policy"])
        self.assertNotIn("boom", response.text)

    def test_head_health_and_login_return_path_for_posts(self):
        self.assertEqual(self.browser().client.head("/healthz").status_code, 200)
        anonymous = self.browser()
        anonymous.get("/login")
        response = anonymous.client.post(
            "/requests/1/comments",
            data={"body": "hi", "csrf_token": anonymous.token},
            headers={"referer": "http://testserver/requests/1"},
        )
        self.assertEqual(response.headers["location"], "/login?next=%2Frequests%2F1")
        foreign = anonymous.client.post(
            "/requests/1/comments",
            data={"body": "hi", "csrf_token": anonymous.token},
            headers={"referer": "https://evil.example/x"},
        )
        self.assertEqual(foreign.headers["location"], "/login?next=%2F")

    def test_field_display_order_must_be_a_whole_number(self):
        admin = self.browser("admin1")
        response = admin.post(
            "/admin/fields/new",
            {"label": "Tier", "field_type": "text", "sort_order": "1.5"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn("Enter a whole number.", response.text)

    def test_retired_choice_value_survives_an_unrelated_edit(self):
        add_field(self.session, "os", "choice", choices=["Windows"])
        asset = add_asset(
            self.session,
            "OS-1",
            self.world.org_a,
            self.world.location,
            custom={"os": "Linux"},
        )
        tech = self.browser("tech1")
        form = tech.get(f"/assets/{asset.id}/edit").text
        self.assertIn("Linux (no longer offered)", form)
        response = tech.post(
            f"/assets/{asset.id}/edit",
            {
                "asset_tag": "OS-1",
                "name": "Renamed",
                "status": "deployed",
                "org_id": str(self.world.org_a.id),
                "location_id": str(self.world.location.id),
                "cf_os": "Linux",
                "version": "1",
            },
        )
        self.assertEqual(response.status_code, 303)
        self.session.refresh(asset)
        self.assertEqual(asset.custom_fields["os"], "Linux")

    def test_error_summary_and_described_hints(self):
        page = self.browser("tech1").post(
            "/assets/new", {"asset_tag": "", "status": "deployed"}
        )
        self.assertIn("data-error-summary", page.text)
        self.assertIn('aria-describedby="asset_tag-error"', page.text)
        self.assertNotIn('style="', page.text)


# --- Services ---------------------------------------------------------------


class ServiceRegressionTests(DbTestCase):
    def p(self, user):
        return self.world.principal(user)

    def test_duplicate_create_race_is_a_validation_error(self):
        service = OrgService(self.session, self.p(self.world.admin))
        with mock.patch("ithub.services.orgs.is_taken", return_value=False):
            with self.assertRaises(ValidationError) as ctx:
                service.create(name="Org A", code="NEWCODE")
        self.assertIn("name", ctx.exception.errors)
        users = UserService(self.session, self.p(self.world.admin), FakeHasher())
        with mock.patch.object(
            self.session, "scalar", wraps=self.session.scalar
        ) as scalar:
            scalar.side_effect = lambda *a, **k: None
            with self.assertRaises(ValidationError):
                users.create(
                    username="user1",
                    password="long enough pass",
                    data=UserInput("Dup", "", "user", self.world.org_a.id),
                )

    def test_case_insensitive_uniqueness_and_strict_text(self):
        orgs = OrgService(self.session, self.p(self.world.admin))
        with self.assertRaises(ValidationError) as ctx:
            orgs.create(name="ORG a", code="orga")
        self.assertEqual(set(ctx.exception.errors), {"name", "code"})
        with self.assertRaises(ValidationError) as ctx:
            orgs.create(name="x" * 121, code="WITH SPACE")
        self.assertEqual(set(ctx.exception.errors), {"name", "code"})
        users = UserService(self.session, self.p(self.world.admin), FakeHasher())
        for email in ("@", "a@", "a@b", "x" * 250 + "@ex.com"):
            with self.subTest(email=email), self.assertRaises(ValidationError):
                users.create(
                    username="valid.name",
                    password="long enough pass",
                    data=UserInput("Name", email, "user", self.world.org_a.id),
                )

    def test_status_changes_cannot_both_win(self):
        submitter = RequestService(self.session, self.p(self.world.user_a))
        ticket = submitter.submit(RequestInput("other", "Race"))
        manager = RequestService(self.session, self.p(self.world.manager))
        manager.change_status(ticket.id, "rejected")
        # A second technician's request still holds the "open" view it loaded.
        set_committed_value(ticket, "status", "open")
        admin = RequestService(self.session, self.p(self.world.admin))
        with self.assertRaises(ConflictError):
            admin.change_status(ticket.id, "in_progress")
        set_committed_value(ticket, "status", "open")
        with self.assertRaises(ConflictError):
            admin.assign(ticket.id, self.world.manager.id)
        self.session.refresh(ticket)
        self.assertEqual((ticket.status, ticket.assignee_id), ("rejected", None))

    def test_last_admin_and_demotion_releases_requests(self):
        users = UserService(self.session, self.p(self.world.admin), FakeHasher())
        second = users.create(
            username="admin2",
            password="long enough pass",
            data=UserInput("Two", "", "admin", None),
        )
        users.set_active(second.id, False)
        other = UserService(self.session, self.p(second), FakeHasher())
        with self.assertRaises(ValidationError):
            other.update(
                self.world.admin.id, UserInput("A", "", "user", self.world.org_a.id)
            )
        ticket = RequestService(self.session, self.p(self.world.user_a)).submit(
            RequestInput("other", "x")
        )
        RequestService(self.session, self.p(self.world.manager)).assign(
            ticket.id, self.world.manager.id
        )
        users.update(
            self.world.manager.id, UserInput("Tech", "", "user", self.world.org_a.id)
        )
        self.session.refresh(ticket)
        self.assertIsNone(ticket.assignee_id)

    def test_user_with_inactive_org_can_still_be_edited(self):
        self.world.org_a.active = False
        self.session.commit()
        users = UserService(self.session, self.p(self.world.admin), FakeHasher())
        updated = users.update(
            self.world.user_a.id, UserInput("New name", "", "user", self.world.org_a.id)
        )
        self.assertEqual(updated.display_name, "New name")
        page = users.search("new", 1, 10)
        self.assertEqual([u.id for u in page.items], [self.world.user_a.id])

    def test_unicode_search_and_exact_lookup(self):
        add_field(self.session, "serial", "text")
        assets = AssetService(self.session, self.p(self.world.manager))
        assets.create(
            AssetInput(
                "SCR-1",
                "ÉCRAN Größe",
                "deployed",
                self.world.org_a.id,
                self.world.location.id,
                None,
                {"serial": "ÄBC-Ü"},
            )
        )
        assets.create(
            AssetInput(
                "SCR-2",
                "Other",
                "deployed",
                self.world.org_a.id,
                self.world.location.id,
                None,
                {"serial": "DUP"},
            )
        )
        assets.create(
            AssetInput(
                "SCR-3",
                "Other",
                "deployed",
                self.world.org_a.id,
                self.world.location.id,
                None,
                {"serial": "dup"},
            )
        )
        for q in ("écran", "ÉCRAN", "größe", "äbc"):
            with self.subTest(q=q):
                self.assertEqual(assets.search(AssetFilters(q=q)).total, 1)
        self.assertIsNone(assets.find_exact("dup"))  # ambiguous
        self.assertIsNone(assets.find_exact("  "))
        self.assertEqual(assets.find_exact("äbc-ü").asset_tag, "SCR-1")

    def test_asset_name_too_long_is_rejected(self):
        assets = AssetService(self.session, self.p(self.world.manager))
        with self.assertRaises(ValidationError) as ctx:
            assets.create(
                AssetInput(
                    "LONG-1",
                    "n" * 201,
                    "deployed",
                    self.world.org_a.id,
                    self.world.location.id,
                )
            )
        self.assertIn("name", ctx.exception.errors)

    def test_field_labels_and_history_presenter(self):
        bus = InProcessEventBus()
        from ithub.domain.events import DomainEvent

        bus.subscribe(DomainEvent, AuditLogHandler(self.session_factory))
        fields = MetadataFieldService(self.session, self.p(self.world.admin))
        fields.create(label="Größe", field_type="text")
        loc2 = add_location(self.session, "Second floor")
        assets = AssetService(self.session, self.p(self.world.manager))
        asset = assets.create(
            AssetInput(
                "H-1",
                "Laptop",
                "deployed",
                self.world.org_a.id,
                self.world.location.id,
                self.world.user_a.id,
                {"grosse": "XL"},
            )
        )
        assets.update(
            asset.id,
            AssetInput(
                "H-1",
                "Laptop",
                "in_repair",
                self.world.org_a.id,
                loc2.id,
                None,
                {"grosse": "XL"},
            ),
            expected_version=1,
        )
        OutboxDispatcher(self.session_factory, bus).dispatch_pending()
        entries = list(
            self.session.scalars(
                select(AuditLogEntry)
                .where(AuditLogEntry.entity_type == "asset")
                .order_by(AuditLogEntry.id.desc())
            )
        )
        items = present_history(
            entries,
            reference_labels(self.session, entries),
            {"grosse": "Größe"},
            entity_labels(self.session, entries),
        )
        update, create = items
        self.assertEqual(update.summary, "updated the asset")
        lines = {line.label: (line.before, line.after) for line in update.lines}
        self.assertEqual(lines["Status"], ("Deployed", "In repair"))
        self.assertEqual(lines["Location"], (self.world.location.name, "Second floor"))
        self.assertEqual(lines["Owner"], ("user1", "—"))
        self.assertTrue(create.collapsed)
        self.assertIn(
            ("Größe", None, "XL"), [(c.label, c.before, c.after) for c in create.lines]
        )
        self.assertEqual(
            (update.record, update.record_url), ("Asset H-1", f"/assets/{asset.id}")
        )


class PresenterUnitTests(unittest.TestCase):
    def test_format_value(self):
        self.assertEqual(
            format_value("status", "in_progress", "request", {}), "In progress"
        )
        self.assertEqual(
            format_value("request_type", "new_asset", "request", {}), "New asset"
        )
        self.assertEqual(
            format_value("role", "manager", "user", {}), "Manager (IT technician)"
        )
        self.assertEqual(format_value("required", True, "metadata_field", {}), "Yes")
        self.assertEqual(
            format_value("choices", ["a", "b"], "metadata_field", {}), "a, b"
        )
        self.assertEqual(format_value("org_id", None, "asset", {}), "—")
        self.assertEqual(format_value("status", "weird", "asset", {}), "weird")

    def test_summaries_for_special_events(self):
        def entry(event_type, entity_type, changes):
            return AuditLogEntry(
                event_id="x",
                occurred_at=utcnow(),
                actor_id=None,
                event_type=event_type,
                entity_type=entity_type,
                entity_id=1,
                changes=changes,
            )

        cases = [
            (
                entry(
                    "RequestAssigned",
                    "request",
                    {"assignee_id": {"from": 2, "to": None}},
                ),
                "unassigned the request",
            ),
            (
                entry("UserUpdated", "user", {"active": {"from": True, "to": False}}),
                "deactivated the account",
            ),
            (
                entry("OrgUpdated", "org", {"active": {"from": False, "to": True}}),
                "reactivated the org",
            ),
            (
                entry("UserUpdated", "user", {"email": {"changed": True}}),
                "updated the account",
            ),
            (entry("SomethingNew", "thing", {}), "something new"),
        ]
        for item_entry, expected in cases:
            with self.subTest(expected=expected):
                item = present_history([item_entry], {}, records={})[0]
                self.assertEqual(item.summary, expected)
                self.assertEqual(item.actor, "System")
        email = present_history([cases[3][0]], {})[0]
        self.assertEqual(
            [(line.label, line.after) for line in email.lines], [("Email", "changed")]
        )

    def test_time_filters(self):
        now = utcnow()
        self.assertEqual(relative_age(now, now), "now")
        self.assertEqual(relative_age(now - timedelta(minutes=5), now), "5m")
        self.assertEqual(relative_age(now - timedelta(hours=3), now), "3h")
        self.assertEqual(relative_age(now - timedelta(days=2), now), "2d")
        self.assertEqual(relative_age(now - timedelta(days=15), now), "2w")
        self.assertEqual(relative_age(None), "")
        self.assertTrue(format_dt(now).endswith("UTC"))
        self.assertEqual(format_dt(None), "")
        self.assertEqual(format_date(None), "")


class FormHelperTests(unittest.TestCase):
    def test_optional_int_bounds(self):
        self.assertEqual(optional_int("42"), 42)
        for raw in (None, "", " ", "abc", "-1", "0", HUGE, "١٢", "1.5"):
            with self.subTest(raw=raw):
                self.assertIsNone(optional_int(raw))
        self.assertEqual(page_number(HUGE), 1)
        self.assertEqual(page_number(str(MAX_PAGE + 5)), MAX_PAGE)

    def test_int_field(self):
        errors: dict[str, str] = {}
        self.assertEqual(int_field(errors, {"n": "-3"}, "n"), -3)
        self.assertEqual(int_field(errors, {}, "n", default=7), 7)
        self.assertEqual(errors, {})
        self.assertEqual(int_field(errors, {"n": "1.5"}, "n"), 0)
        self.assertIn("n", errors)


class MetadataStrictnessTests(unittest.TestCase):
    def test_strict_formats(self):
        number = FieldDefinition("n", "N", FieldType.NUMBER)
        day = FieldDefinition("d", "D", FieldType.DATE)
        for definition, raw in (
            (number, "1_000"),
            (number, "١٢٣"),
            (day, "20240101"),
            (day, "2024-W01-1"),
        ):
            with self.subTest(raw=raw), self.assertRaises(MetadataValidationError):
                validate_values([definition], {definition.key: raw})
        with self.assertRaises(ValueError):
            normalize_mac("a:a:b:b:c:c:d:d:e:e:f:f")
        self.assertEqual(normalize_mac("aa-bb-cc-dd-ee-ff"), "AA:BB:CC:DD:EE:FF")

    def test_keys_choices_and_kept_values(self):
        self.assertEqual(slugify_key("Größe"), "grosse")
        self.assertEqual(slugify_key("日本語"), "")
        self.assertEqual(parse_choices("Linux, linux, LINUX, Mac"), ("Linux", "Mac"))
        choice = FieldDefinition("os", "OS", FieldType.CHOICE, choices=("Mac",))
        self.assertEqual(
            validate_values([choice], {"os": "Linux"}, existing={"os": "Linux"}),
            {"os": "Linux"},
        )
        with self.assertRaises(MetadataValidationError):
            validate_values([choice], {"os": "Linux"}, existing={"os": "Mac"})

    def test_field_service_reports_untranslatable_labels(self):
        engine_case = DbTestCase()
        engine_case.setUp()
        self.addCleanup(engine_case.doCleanups)
        service = MetadataFieldService(
            engine_case.session, Principal(engine_case.world.admin.id, Role.ADMIN)
        )
        with self.assertRaises(ValidationError) as ctx:
            service.create(label="日本語", field_type="text")
        self.assertIn("key", ctx.exception.errors)


# --- CLI and logging --------------------------------------------------------


class CliAndLoggingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(
            database_url=f"sqlite:///{Path(directory.name) / 'x.db'}"
        )

    def run_cli(self, argv, stdin=""):
        err = io.StringIO()
        with (
            mock.patch("sys.stdout", io.StringIO()),
            mock.patch("sys.stderr", err),
            mock.patch("sys.stdin", io.StringIO(stdin)),
            mock.patch("logging.config.fileConfig"),
        ):
            code = cli.main(argv, settings=self.settings)
        return code, err.getvalue()

    def test_create_admin_on_unmigrated_database(self):
        code, err = self.run_cli(
            ["create-admin", "--username", "root", "--password-stdin"],
            stdin="long enough pass\n",
        )
        self.assertEqual(code, 1)
        self.assertIn("Run `ithub migrate` first", err)

    def test_password_stdin_strips_windows_newlines(self):
        with mock.patch("sys.stdin", io.StringIO("long enough pass\r\n")):
            self.assertEqual(cli._read_password(input, True), "long enough pass")

    def test_app_logging_configured_once(self):
        app_logger = logging.getLogger("ithub")
        saved = (list(app_logger.handlers), app_logger.level, app_logger.propagate)
        self.addCleanup(
            lambda: (
                setattr(app_logger, "handlers", saved[0]),
                app_logger.setLevel(saved[1]),
                setattr(app_logger, "propagate", saved[2]),
            )
        )
        app_logger.handlers = []
        configure_app_logging()
        configure_app_logging()
        self.assertEqual(len(app_logger.handlers), 1)
        self.assertEqual(app_logger.level, logging.INFO)


if __name__ == "__main__":
    unittest.main()


class FinishReviewFixTests(AppTestCase):
    """Fixes from the design finish review."""

    def test_checkbox_conflict_shows_the_saved_value(self):
        add_field(self.session, "encrypted", "boolean", label="Disk encrypted")
        asset = add_asset(
            self.session,
            "ENC-1",
            self.world.org_a,
            self.world.location,
            custom={"encrypted": True},
        )
        asset.name = "Changed elsewhere"
        self.session.commit()  # bumps the version to 2
        form = {
            "asset_tag": "ENC-1",
            "name": "Mine",
            "status": "deployed",
            "org_id": str(self.world.org_a.id),
            "location_id": str(self.world.location.id),
            "version": "1",
        }
        page = self.browser("tech1").post(f"/assets/{asset.id}/edit", form)
        self.assertEqual(page.status_code, 409)
        self.assertIn("Saved by someone else: Yes", page.text)
        same = self.browser("tech1").post(
            f"/assets/{asset.id}/edit", {**form, "cf_encrypted": "on"}
        )
        self.assertNotIn("Saved by someone else: Yes", same.text)

    def test_error_page_has_no_kicker_and_asset_rows_have_phone_summary(self):
        page = self.browser("user1").get("/assets/424242")
        self.assertEqual(page.status_code, 404)
        self.assertNotIn('class="code"', page.text)
        self.assertIn("(Error 404)", page.text)
        add_asset(self.session, "SUM-1", self.world.org_a, self.world.location)
        listing = self.browser("tech1").get("/assets").text
        self.assertIn('class="only-sm c-line3"', listing)


class HistoryGroupingTests(unittest.TestCase):
    def test_day_labels_and_grouping(self):
        from types import SimpleNamespace

        from ithub.web.templating import clock, day_label, groupby_day

        now = utcnow()
        self.assertEqual(day_label(now, now), "Today")
        self.assertEqual(day_label(now - timedelta(days=1), now), "Yesterday")
        self.assertEqual(
            day_label(now - timedelta(days=9), now),
            format_date(now - timedelta(days=9)),
        )
        items = [
            SimpleNamespace(when=now),
            SimpleNamespace(when=now),
            SimpleNamespace(when=now - timedelta(days=3)),
        ]
        groups = groupby_day(items)
        self.assertEqual([len(g[1]) for g in groups], [2, 1])
        self.assertEqual(groups[0][0], "Today")
        self.assertRegex(clock(now), r"^\d\d:\d\d$")
        self.assertEqual(clock(None), "")
