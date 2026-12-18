"""End-to-end tests of the web UI through FastAPI's TestClient."""

import unittest

from sqlalchemy import select

from ithub.db.models import (
    Asset,
    AssetRequest,
    AuditLogEntry,
    Location,
    MetadataField,
    Org,
    User,
)
from ithub.domain.roles import Role
from tests.fixtures.support import (
    DEFAULT_PASSWORD,
    AppTestCase,
    add_asset,
    add_field,
    add_location,
    add_user,
)


class AuthTests(AppTestCase):
    def test_pages_redirect_to_login(self):
        browser = self.browser()
        response = browser.get("/assets?q=x")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/login?next=%2Fassets%3Fq%3Dx")

    def test_htmx_requests_get_hx_redirect(self):
        response = self.browser().get("/assets", headers={"HX-Request": "true"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["HX-Redirect"], "/login")

    def test_login_success_follows_safe_next(self):
        browser = self.browser()
        browser.get("/login")
        response = browser.post(
            "/login",
            {"username": "user1", "password": DEFAULT_PASSWORD, "next": "/requests"},
        )
        self.assertEqual(
            (response.status_code, response.headers["location"]), (303, "/requests")
        )
        self.assertEqual(browser.get("/login").status_code, 303)  # already signed in

    def test_open_redirects_are_blocked(self):
        for target in ("https://evil.example", "//evil.example", "/\\evil"):
            with self.subTest(target=target):
                browser = self.browser()
                browser.get("/login")
                response = browser.post(
                    "/login",
                    {"username": "user1", "password": DEFAULT_PASSWORD, "next": target},
                )
                self.assertEqual(response.headers["location"], "/")

    def test_bad_credentials(self):
        browser = self.browser()
        browser.get("/login")
        response = browser.post("/login", {"username": "user1", "password": "nope"})
        self.assertEqual(response.status_code, 401)
        self.assertIn("match an active account", response.text)

    def test_logout(self):
        browser = self.browser("user1")
        self.assertEqual(browser.post("/logout").status_code, 303)
        self.assertEqual(browser.get("/").status_code, 303)

    def test_post_without_csrf_token_is_rejected(self):
        browser = self.browser("admin1")
        response = browser.post(
            "/admin/orgs/new", {"name": "X", "code": "X"}, csrf=False
        )
        self.assertEqual(response.status_code, 403)
        response = browser.post(
            "/admin/orgs/new",
            {"name": "X", "code": "X", "csrf_token": "forged"},
            csrf=False,
        )
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(self.session.scalar(select(Org).where(Org.code == "X")))

    def test_csrf_header_is_accepted(self):
        browser = self.browser("admin1")
        browser.get("/")
        response = browser.client.post(
            "/admin/orgs/new",
            data={"name": "Via HTMX", "code": "HX"},
            headers={"X-CSRF-Token": browser.token},
        )
        self.assertEqual(response.status_code, 303)

    def test_login_itself_requires_csrf(self):
        browser = self.browser()
        response = browser.post(
            "/login", {"username": "user1", "password": DEFAULT_PASSWORD}, csrf=False
        )
        self.assertEqual(response.status_code, 403)

    def test_deactivated_user_is_signed_out(self):
        browser = self.browser("user1")
        self.world.user_a.active = False
        self.session.commit()
        self.assertEqual(browser.get("/").status_code, 303)

    def test_password_reset_ends_existing_sessions(self):
        user_browser = self.browser("user1")
        admin = self.browser("admin1")
        response = admin.post(
            f"/admin/users/{self.world.user_a.id}/password",
            {"password": "brand new password"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(user_browser.get("/").status_code, 303)
        self.assertEqual(
            self.browser().login("user1", "brand new password").status_code, 303
        )

    def test_change_own_password_keeps_session(self):
        browser = self.browser("user1")
        browser.get("/account/password")
        mismatch = browser.post(
            "/account/password",
            {
                "current_password": DEFAULT_PASSWORD,
                "password": "a" * 12,
                "password_confirm": "b" * 12,
            },
        )
        self.assertEqual(mismatch.status_code, 422)
        wrong = browser.post(
            "/account/password",
            {
                "current_password": "wrong",
                "password": "a" * 12,
                "password_confirm": "a" * 12,
            },
        )
        self.assertEqual(wrong.status_code, 422)
        ok = browser.post(
            "/account/password",
            {
                "current_password": DEFAULT_PASSWORD,
                "password": "a" * 12,
                "password_confirm": "a" * 12,
            },
        )
        self.assertEqual(ok.status_code, 303)
        self.assertEqual(browser.get("/").status_code, 200)


class RbacMatrixTests(AppTestCase):
    """Route x role -> status code, for GET pages."""

    def setUp(self):
        super().setUp()
        self.asset_a = add_asset(
            self.session, "A-1", self.world.org_a, self.world.location
        )
        self.asset_b = add_asset(
            self.session, "B-1", self.world.org_b, self.world.location
        )

    def test_get_matrix(self):
        a, b = self.asset_a.id, self.asset_b.id
        loc, org = self.world.location.id, self.world.org_a.id
        user_id = self.world.user_a.id
        #        route                                   admin manager user
        matrix = [
            ("/", 200, 200, 200),
            ("/assets", 200, 200, 200),
            (f"/assets/{a}", 200, 200, 200),
            (f"/assets/{b}", 200, 200, 404),
            ("/assets/new", 200, 200, 403),
            (f"/assets/{a}/edit", 200, 200, 403),
            ("/requests", 200, 200, 200),
            ("/requests/new", 200, 200, 200),
            ("/locations", 200, 200, 403),
            ("/locations/new", 200, 200, 403),
            (f"/locations/{loc}/edit", 200, 403, 403),  # shared: admins only
            ("/admin/orgs", 200, 403, 403),
            ("/admin/orgs/new", 200, 403, 403),
            (f"/admin/orgs/{org}/edit", 200, 403, 403),
            ("/admin/fields", 200, 403, 403),
            ("/admin/fields/new", 200, 403, 403),
            ("/admin/users", 200, 403, 403),
            ("/admin/users/new", 200, 403, 403),
            (f"/admin/users/{user_id}/edit", 200, 403, 403),
            ("/admin/audit", 200, 200, 403),
            ("/account/password", 200, 200, 200),
        ]
        browsers = {
            "admin": self.browser("admin1"),
            "manager": self.browser("tech1"),
            "user": self.browser("user1"),
        }
        for route, *expected in matrix:
            for (role, browser), status in zip(browsers.items(), expected, strict=True):
                with self.subTest(route=route, role=role):
                    self.assertEqual(browser.get(route).status_code, status)

    def test_post_matrix_for_restricted_actions(self):
        user = self.browser("user1")
        manager = self.browser("tech1")
        cases = [
            (user, "/assets/new", {"asset_tag": "X"}, 403),
            (user, "/locations/new", {"name": "X"}, 403),
            (manager, "/admin/orgs/new", {"name": "X", "code": "X"}, 403),
            (manager, "/admin/fields/new", {"label": "X", "field_type": "text"}, 403),
            (manager, "/admin/users/new", {"username": "x"}, 403),
            (user, "/requests/999/assign", {"assignee_id": "me"}, 403),
        ]
        for browser, url, data, status in cases:
            with self.subTest(url=url):
                self.assertEqual(browser.post(url, data).status_code, status)

    def test_nav_shows_only_permitted_links(self):
        user_page = self.browser("user1").get("/").text
        self.assertNotIn('href="/admin/orgs"', user_page)
        self.assertNotIn('href="/locations"', user_page)
        manager_page = self.browser("tech1").get("/").text
        self.assertIn('href="/locations"', manager_page)
        self.assertIn('href="/admin/audit"', manager_page)
        self.assertNotIn('href="/admin/orgs"', manager_page)
        admin_page = self.browser("admin1").get("/").text
        self.assertIn('href="/admin/fields"', admin_page)
        self.assertIn('href="/admin/users"', admin_page)


class AssetFlowTests(AppTestCase):
    def setUp(self):
        super().setUp()
        add_field(
            self.session, "mac", "mac_address", label="MAC address", required=True
        )
        add_field(self.session, "encrypted", "boolean", label="Encrypted")
        add_field(self.session, "tier", "choice", choices=["gold", "silver"])
        add_field(self.session, "ram", "number")
        add_field(self.session, "purchased", "date")
        add_field(self.session, "ip", "ip_address")
        add_field(self.session, "notes", "text")

    def form(self, **overrides):
        data = {
            "asset_tag": "it-100",
            "name": "ThinkPad",
            "status": "deployed",
            "org_id": str(self.world.org_a.id),
            "location_id": str(self.world.location.id),
            "owner_id": str(self.world.user_a.id),
            "cf_mac": "aa:bb:cc:dd:ee:01",
            "cf_encrypted": "on",
            "cf_tier": "gold",
        }
        data.update(overrides)
        return data

    def test_create_view_edit_and_history(self):
        tech = self.browser("tech1")
        page = tech.get("/assets/new")
        self.assertIn("MAC address", page.text)
        response = tech.post("/assets/new", self.form())
        self.assertEqual(response.status_code, 303)
        asset = self.session.scalar(select(Asset).where(Asset.asset_tag == "IT-100"))
        self.assertEqual(response.headers["location"], f"/assets/{asset.id}")
        self.assertEqual(asset.custom_fields["mac"], "AA:BB:CC:DD:EE:01")

        detail = tech.get(f"/assets/{asset.id}")
        self.assertIn("Asset IT-100 created.", detail.text)
        self.assertIn("AA:BB:CC:DD:EE:01", detail.text)

        edit = tech.get(f"/assets/{asset.id}/edit")
        self.assertIn('name="version" value="1"', edit.text)
        response = tech.post(
            f"/assets/{asset.id}/edit",
            self.form(status="in_repair", version="1", cf_encrypted=""),
        )
        self.assertEqual(response.status_code, 303)

        self.assertEqual(self.dispatch(), 2)
        history = tech.get(f"/assets/{asset.id}").text
        self.assertIn("created the asset", history)
        self.assertIn("updated the asset", history)
        self.assertIn("Org A", history)  # org_id resolved to its name

    def test_detail_tabs(self):
        tech = self.browser("tech1")
        tech.post("/assets/new", self.form())
        asset = self.session.scalar(select(Asset).where(Asset.asset_tag == "IT-100"))
        url = f"/assets/{asset.id}"
        for n in range(6):
            tech.post(f"{url}/edit", self.form(name=f"Rename {n}", version=str(n + 1)))
        self.dispatch()
        overview = tech.get(url).text
        self.assertIn("See all 7 changes", overview)  # five shown, then a link
        self.assertNotIn("created the asset", overview)
        self.assertNotIn("?tab=intune", overview)  # no Intune without Graph
        self.assertIn("created the asset", tech.get(url + "?tab=history").text)
        requests = tech.get(url + "?tab=requests").text
        self.assertIn("No requests for this asset", requests)
        self.assertNotIn("Metadata", requests)

    def test_validation_errors_redisplay_form(self):
        tech = self.browser("tech1")
        response = tech.post(
            "/assets/new", self.form(asset_tag="", cf_mac="bad", cf_ram="x")
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn("Asset tag is required.", response.text)
        self.assertIn("Enter a MAC address", response.text)
        self.assertIn('value="bad"', response.text)

    def test_edit_validation_error_and_conflict(self):
        tech = self.browser("tech1")
        tech.post("/assets/new", self.form())
        asset = self.session.scalar(select(Asset).where(Asset.asset_tag == "IT-100"))
        bad = tech.post(
            f"/assets/{asset.id}/edit", self.form(version="1", status="lost")
        )
        self.assertEqual(bad.status_code, 422)
        ok = tech.post(
            f"/assets/{asset.id}/edit", self.form(version="1", name="Renamed")
        )
        self.assertEqual(ok.status_code, 303)
        stale = tech.post(
            f"/assets/{asset.id}/edit", self.form(version="1", name="Stale")
        )
        self.assertEqual(stale.status_code, 409)
        self.assertIn("Someone else saved this asset", stale.text)
        self.assertIn('value="Stale"', stale.text)  # the user's edit survives
        self.assertIn("Saved by someone else: Renamed", stale.text)

    def test_list_search_and_htmx_partial(self):
        add_asset(
            self.session, "SRCH-1", self.world.org_a, self.world.location, name="Dock"
        )
        add_asset(
            self.session,
            "OTHER-1",
            self.world.org_b,
            self.world.location,
            name="Monitor",
        )
        user = self.browser("user1")
        full = user.get("/assets")
        self.assertIn("SRCH-1", full.text)
        self.assertNotIn("OTHER-1", full.text)
        self.assertIn('role="search"', full.text)
        self.assertIn('id="asset-results"', full.text)
        partial = user.get(
            "/assets?q=dock&status=deployed&org_id=&location_id=",
            headers={"HX-Request": "true", "HX-Target": "asset-results"},
        )
        self.assertEqual(partial.status_code, 200)
        self.assertIn("SRCH-1", partial.text)
        self.assertNotIn("<html", partial.text)

    def test_pagination_links(self):
        self.app.state.settings.page_size = 2
        for i in range(3):
            add_asset(self.session, f"PG-{i}", self.world.org_a, self.world.location)
        page = self.browser("tech1").get("/assets?q=pg")
        self.assertIn("1–2 of 3 assets", page.text)
        self.assertIn("page=2", page.text)


class RequestFlowTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.asset = add_asset(
            self.session,
            "A-1",
            self.world.org_a,
            self.world.location,
            owner=self.world.user_a,
        )

    def submit(self, browser, **overrides):
        data = {
            "request_type": "repair",
            "title": "Fan noise",
            "asset_tag": "a-1",
            "description": "Loud",
        }
        data.update(overrides)
        return browser.post("/requests/new", data)

    def test_user_submits_and_tech_resolves(self):
        user = self.browser("user1")
        form = user.get(f"/requests/new?asset_id={self.asset.id}")
        self.assertIn('value="A-1"', form.text)
        response = self.submit(user)
        self.assertEqual(response.status_code, 303)
        ticket = self.session.scalar(select(AssetRequest))
        self.assertEqual(ticket.requester_id, self.world.user_a.id)

        tech = self.browser("tech1")
        self.assertIn("Fan noise", tech.get("/").text)  # unassigned queue
        self.assertEqual(
            tech.post(
                f"/requests/{ticket.id}/assign", {"assignee_id": "me"}
            ).status_code,
            303,
        )
        self.assertEqual(
            tech.post(
                f"/requests/{ticket.id}/status", {"status": "in_progress"}
            ).status_code,
            303,
        )
        self.assertEqual(
            tech.post(
                f"/requests/{ticket.id}/status", {"status": "fulfilled"}
            ).status_code,
            303,
        )
        bad = tech.post(f"/requests/{ticket.id}/status", {"status": "open"})
        self.assertEqual(bad.status_code, 422)
        bad_assign = tech.post(f"/requests/{ticket.id}/assign", {"assignee_id": ""})
        self.assertEqual(bad_assign.status_code, 422)

        self.dispatch()
        detail = user.get(f"/requests/{ticket.id}")
        self.assertIn("Fulfilled", detail.text)
        self.assertIn("changed the status", detail.text)
        kinds = [n.kind for n in self.notifier.sent]
        self.assertIn("RequestSubmitted", kinds)
        self.assertIn("RequestStatusChanged", kinds)

    def test_submit_errors(self):
        user = self.browser("user1")
        add_asset(self.session, "B-9", self.world.org_b, self.world.location)
        hidden = self.submit(user, asset_tag="B-9")
        self.assertEqual(hidden.status_code, 422)
        self.assertIn("No asset with that tag is visible to you.", hidden.text)
        missing = self.submit(user, asset_tag="", title="")
        self.assertEqual(missing.status_code, 422)
        self.assertIn("must name an asset", missing.text)

    def test_user_cannot_see_others_requests(self):
        self.submit(self.browser("user1"))
        ticket = self.session.scalar(select(AssetRequest))
        self.assertEqual(
            self.browser("user2").get(f"/requests/{ticket.id}").status_code, 404
        )
        listing = self.browser("user2").get("/requests?scope=all&status=any")
        self.assertNotIn("Fan noise", listing.text)

    def test_request_list_filters(self):
        self.submit(self.browser("user1"))
        tech = self.browser("tech1")
        for query in (
            "",
            "?status=any",
            "?status=open",
            "?scope=unassigned",
            "?scope=bogus&status=bogus",
        ):
            with self.subTest(query=query):
                response = tech.get(f"/requests{query}")
                self.assertEqual(response.status_code, 200)
                self.assertIn("Fan noise", response.text)
        self.assertNotIn("Fan noise", tech.get("/requests?status=fulfilled").text)

    def test_comments_plain_and_htmx(self):
        user = self.browser("user1")
        self.submit(user)
        ticket = self.session.scalar(select(AssetRequest))
        plain = user.post(f"/requests/{ticket.id}/comments", {"body": "Any update?"})
        self.assertEqual(plain.status_code, 303)
        empty = user.post(f"/requests/{ticket.id}/comments", {"body": " "})
        self.assertEqual(empty.status_code, 422)

        tech = self.browser("tech1")
        tech.get(f"/requests/{ticket.id}")
        htmx = tech.client.post(
            f"/requests/{ticket.id}/comments",
            data={"body": "Parts on order"},
            headers={"HX-Request": "true", "X-CSRF-Token": tech.token},
        )
        self.assertEqual(htmx.status_code, 200)
        self.assertIn('id="comments"', htmx.text)
        self.assertIn("Any update?", htmx.text)
        self.assertIn("Parts on order", htmx.text)
        self.assertNotIn("<html", htmx.text)
        htmx_error = tech.client.post(
            f"/requests/{ticket.id}/comments",
            data={"body": ""},
            headers={"HX-Request": "true", "X-CSRF-Token": tech.token},
        )
        self.assertIn("Write a comment first.", htmx_error.text)

    def test_requester_cancels(self):
        user = self.browser("user1")
        self.submit(user)
        ticket = self.session.scalar(select(AssetRequest))
        self.assertIn("Cancel request", user.get(f"/requests/{ticket.id}").text)
        self.assertEqual(
            user.post(
                f"/requests/{ticket.id}/status", {"status": "cancelled"}
            ).status_code,
            303,
        )


class AdminFlowTests(AppTestCase):
    def test_org_crud(self):
        admin = self.browser("admin1")
        self.assertEqual(
            admin.post("/admin/orgs/new", {"name": "", "code": ""}).status_code, 422
        )
        self.assertEqual(
            admin.post("/admin/orgs/new", {"name": "Sales", "code": "sal"}).status_code,
            303,
        )
        org = self.session.scalar(select(Org).where(Org.code == "SAL"))
        self.assertIn("Sales", admin.get("/admin/orgs").text)
        self.assertEqual(
            admin.post(
                f"/admin/orgs/{org.id}/edit", {"name": "Org A", "code": "SAL"}
            ).status_code,
            422,
        )
        self.assertEqual(
            admin.post(
                f"/admin/orgs/{org.id}/edit", {"name": "Sales EU", "code": "SAL"}
            ).status_code,
            303,
        )
        self.assertEqual(
            admin.post(f"/admin/orgs/{org.id}/active", {}).status_code, 303
        )
        self.session.refresh(org)
        self.assertFalse(org.active)
        self.assertEqual(
            admin.post(f"/admin/orgs/{org.id}/active", {"active": "on"}).status_code,
            303,
        )
        self.session.refresh(org)
        self.assertTrue(org.active)
        self.assertEqual(admin.get("/admin/orgs/999/edit").status_code, 404)

    def test_location_crud_by_manager(self):
        tech = self.browser("tech1")
        org = str(self.world.org_a.id)
        self.assertEqual(
            tech.post("/locations/new", {"name": "", "org_id": org}).status_code, 422
        )
        self.assertEqual(
            tech.post(
                "/locations/new", {"name": "Lab", "site": "HQ", "org_id": org}
            ).status_code,
            303,
        )
        location = self.session.scalar(select(Location).where(Location.name == "Lab"))
        self.assertEqual(location.org_id, self.world.org_a.id)
        self.assertEqual(
            tech.post(
                f"/locations/{location.id}/edit",
                {"name": "HQ Room 101", "org_id": org},
            ).status_code,
            422,
        )
        self.assertEqual(
            tech.post(
                f"/locations/{location.id}/edit", {"name": "Lab 2", "org_id": org}
            ).status_code,
            303,
        )
        self.assertEqual(
            tech.post(f"/locations/{location.id}/active", {}).status_code, 303
        )
        self.assertIn("Inactive", tech.get("/locations").text)

    def test_field_crud(self):
        admin = self.browser("admin1")
        self.assertEqual(
            admin.post(
                "/admin/fields/new", {"label": "", "field_type": "text"}
            ).status_code,
            422,
        )
        created = admin.post(
            "/admin/fields/new",
            {
                "label": "Tier",
                "field_type": "choice",
                "choices": "gold\nsilver",
                "required": "on",
                "sort_order": "2",
            },
        )
        self.assertEqual(created.status_code, 303)
        field = self.session.scalar(
            select(MetadataField).where(MetadataField.key == "tier")
        )
        self.assertEqual(
            (field.choices, field.required, field.sort_order),
            (["gold", "silver"], True, 2),
        )
        edit = admin.get(f"/admin/fields/{field.id}/edit")
        self.assertIn("fixed once a field exists", edit.text)
        self.assertEqual(
            admin.post(
                f"/admin/fields/{field.id}/edit", {"label": "Tier", "choices": ""}
            ).status_code,
            422,
        )
        self.assertEqual(
            admin.post(
                f"/admin/fields/{field.id}/edit",
                {"label": "Support tier", "choices": "gold"},
            ).status_code,
            303,
        )
        self.assertEqual(
            admin.post(f"/admin/fields/{field.id}/active", {}).status_code, 303
        )
        self.assertIn("Retired", admin.get("/admin/fields").text)

    def test_user_crud(self):
        admin = self.browser("admin1")
        bad = admin.post(
            "/admin/users/new", {"username": "x", "password": "short", "role": "user"}
        )
        self.assertEqual(bad.status_code, 422)
        self.assertNotIn('value="short"', bad.text)
        created = admin.post(
            "/admin/users/new",
            {
                "username": "new.tech",
                "display_name": "New Tech",
                "email": "new.tech@example.test",
                "role": "manager",
                "password": "a long enough password",
            },
        )
        self.assertEqual(created.status_code, 303)
        user = self.session.scalar(select(User).where(User.username == "new.tech"))
        self.assertEqual(
            admin.post(
                f"/admin/users/{user.id}/edit", {"display_name": "", "role": "manager"}
            ).status_code,
            422,
        )
        self.assertEqual(
            admin.post(
                f"/admin/users/{user.id}/edit",
                {
                    "display_name": "Tech",
                    "role": "user",
                    "org_id": str(self.world.org_a.id),
                },
            ).status_code,
            303,
        )
        self.assertEqual(
            admin.post(
                f"/admin/users/{user.id}/password", {"password": "x"}
            ).status_code,
            422,
        )
        self.assertEqual(
            admin.post(f"/admin/users/{user.id}/active", {}).status_code, 303
        )
        self_deactivate = admin.post(f"/admin/users/{self.world.admin.id}/active", {})
        self.assertEqual(self_deactivate.status_code, 303)
        self.assertIn(
            "cannot deactivate your own account", admin.get("/admin/users").text
        )
        own_edit = admin.get(f"/admin/users/{self.world.admin.id}/edit")
        self.assertIn("You can't change your own role.", own_edit.text)

    def test_audit_log_page(self):
        admin = self.browser("admin1")
        admin.post("/admin/orgs/new", {"name": "Sales", "code": "SAL"})
        self.dispatch()
        self.assertEqual(
            self.session.scalar(select(AuditLogEntry.event_type)), "OrgCreated"
        )
        page = admin.get("/admin/audit?entity_type=org")
        self.assertIn("created the org", page.text)
        self.assertIn("1 entry", page.text)
        self.assertEqual(
            admin.get("/admin/audit?entity_type=bogus&page=x").status_code, 200
        )

    def test_audit_log_renders_list_and_boolean_values(self):
        """Regression: list-valued changes (field choices) crashed the audit page."""
        admin = self.browser("admin1")
        admin.post(
            "/admin/fields/new",
            {"label": "Tier", "field_type": "choice", "choices": "gold\nsilver"},
        )
        admin.post("/admin/fields/new", {"label": "Notes", "field_type": "text"})
        self.dispatch()
        page = admin.get("/admin/audit")
        self.assertEqual(page.status_code, 200)
        self.assertIn("gold, silver", page.text)
        self.assertRegex(page.text, r"Required</span>\s*No</div>")
        self.assertIn("Show 5 recorded values", page.text)
        self.assertIn("1–2 of 2 entries", page.text)


class OrgLocationTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.a_lab = add_location(self.session, "A Lab", org=self.world.org_a)
        self.b_lab = add_location(self.session, "B Lab", org=self.world.org_b)

    def test_locations_page_shows_own_org_and_shared_only(self):
        page = self.browser("tech1").get("/locations").text
        self.assertIn(f'href="/locations/{self.a_lab.id}/edit"', page)
        self.assertIn("HQ Room 101", page)
        self.assertNotIn(f'href="/locations/{self.world.location.id}/edit"', page)
        self.assertNotIn("B Lab", page)
        self.assertIn("maintained by administrators", page)
        self.assertLess(page.index("Org A"), page.index("Shared with every org"))
        admin_page = self.browser("admin1").get("/locations").text
        self.assertNotIn("maintained by administrators", admin_page)
        self.assertLess(admin_page.index("Org B"), admin_page.index("Shared with"))
        self.assertIn(f'href="/locations/{self.b_lab.id}/edit"', admin_page)
        self.assertIn(f'href="/locations/{self.world.location.id}/edit"', admin_page)

    def test_manager_form_fixes_the_org(self):
        page = self.browser("tech1").get("/locations/new").text
        self.assertIn(
            f'<input type="hidden" name="org_id" value="{self.world.org_a.id}">', page
        )
        self.assertNotIn("Shared by every org", page)
        self.assertIn(
            "Shared by every org", self.browser("admin1").get("/locations/new").text
        )

    def test_manager_cannot_post_to_other_orgs(self):
        tech = self.browser("tech1")
        org_b = str(self.world.org_b.id)
        cases = [
            ("/locations/new", {"name": "Sneaky", "org_id": org_b}),
            ("/locations/new", {"name": "Sneaky"}),
            (f"/locations/{self.b_lab.id}/edit", {"name": "B Lab", "org_id": org_b}),
            (f"/locations/{self.b_lab.id}/active", {}),
            (f"/locations/{self.world.location.id}/active", {}),
        ]
        for url, data in cases:
            with self.subTest(url=url, data=data):
                self.assertEqual(tech.post(url, data).status_code, 403)
        self.session.expire_all()
        self.assertTrue(self.session.get(Location, self.b_lab.id).active)

    def test_admin_creates_a_shared_location(self):
        admin = self.browser("admin1")
        self.assertEqual(
            admin.post("/locations/new", {"name": "Depot"}).status_code, 303
        )
        depot = self.session.scalar(select(Location).where(Location.name == "Depot"))
        self.assertIsNone(depot.org_id)

    def test_orgless_manager_cannot_add(self):
        add_user(self.session, "tech2", Role.MANAGER)
        tech = self.browser("tech2")
        page = tech.get("/locations").text
        self.assertNotIn('href="/locations/new"', page)
        self.assertIn("You're not assigned to an org.", page)
        self.assertEqual(tech.get("/locations/new").status_code, 403)

    def test_asset_form_offers_the_orgs_locations(self):
        page = self.browser("tech1").get("/assets/new").text
        self.assertIn(f'<option value="{self.world.org_a.id}" selected>', page)
        self.assertIn("A Lab", page)
        self.assertNotIn("B Lab", page)
        self.assertIn('hx-get="/assets/location-options"', page)

    def test_asset_location_options_follow_the_org(self):
        tech = self.browser("tech1")
        org_b = self.world.org_b.id
        options = tech.get(
            f"/assets/location-options?org_id={org_b}&location_id={self.b_lab.id}"
        ).text
        self.assertIn(
            f'<option value="{self.b_lab.id}" selected>B Lab</option>', options
        )
        self.assertIn("HQ Room 101", options)
        self.assertNotIn("A Lab", options)
        self.assertEqual(
            self.browser("user1").get("/assets/location-options").status_code, 403
        )

    def test_request_location_options_follow_the_org(self):
        user = self.browser("user1")
        mine = user.get("/requests/location-options?target_org_id=").text
        self.assertIn("A Lab", mine)
        self.assertNotIn("B Lab", mine)
        self.assertIn("Keep current location", mine)
        theirs = user.get(
            f"/requests/location-options?target_org_id={self.world.org_b.id}"
        ).text
        self.assertIn("B Lab", theirs)
        self.assertNotIn("A Lab", theirs)
        form = user.get("/requests/new").text
        self.assertIn("A Lab", form)
        self.assertNotIn("B Lab", form)

    def test_asset_save_rejects_another_orgs_location(self):
        tech = self.browser("tech1")
        response = tech.post(
            "/assets/new",
            {
                "asset_tag": "X-1",
                "status": "deployed",
                "org_id": str(self.world.org_a.id),
                "location_id": str(self.b_lab.id),
            },
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn("Pick a location in this org, or a shared one.", response.text)


class MiscWebTests(AppTestCase):
    def test_health_and_security_headers(self):
        response = self.browser().get("/healthz")
        self.assertEqual(response.json(), {"status": "ok"})
        self.assertIn("default-src 'self'", response.headers["content-security-policy"])
        self.assertEqual(response.headers["x-frame-options"], "DENY")

    def test_health_reports_database_failure(self):
        from unittest import mock

        with mock.patch(
            "sqlalchemy.orm.Session.execute", side_effect=RuntimeError("db down")
        ):
            response = self.browser().get("/healthz")
        self.assertEqual(response.status_code, 503)

    def test_unknown_page_and_bad_params(self):
        browser = self.browser("user1")
        self.assertEqual(browser.get("/nope").status_code, 404)
        self.assertEqual(browser.get("/assets/not-a-number").status_code, 400)

    def test_static_assets_served(self):
        browser = self.browser()
        for path in (
            "/static/htmx-2.0.11.min.js",
            "/static/icons.svg",
            "/static/app.js",
            "/static/fonts/inter-latin.woff2",
            "/static/app.css",
        ):
            with self.subTest(path=path):
                self.assertEqual(browser.get(path).status_code, 200)


if __name__ == "__main__":
    unittest.main()
