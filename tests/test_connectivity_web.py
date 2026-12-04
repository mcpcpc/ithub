"""End-to-end tests of the connectivity page and org groups, with a fake source."""

import html as html_lib
import unittest
from datetime import datetime, timedelta

from sqlalchemy import select

from ithub.db.models import Base, OrgIntuneGroup
from ithub.domain.connectivity import DeviceInventoryError, IntuneDevice
from ithub.main import create_app
from ithub.services.connectivity import DeviceSnapshot
from ithub.timeutil import utcnow
from ithub.web.templating import format_span, relative_age_long
from tests.fixtures.support import (
    AppTestCase,
    Browser,
    FakeHasher,
    RecordingNotifier,
    World,
    add_asset,
    add_location,
    add_org,
    make_settings,
)

PAGE = "/assets/connectivity"
G_A = "620f4e42-17bf-41e0-af23-45c913e9d6bd"
G_B = "00000000-0000-4000-8000-00000000000b"


class FakeSource:
    """A device source whose answer each test sets directly."""

    def __init__(self):
        self.devices: list[IntuneDevice] = []
        self.failed: dict[str, str] = {}
        self.error = ""
        self.failure: str | None = None
        self.requests: list[tuple[frozenset, bool]] = []

    def snapshot(self, group_ids, *, refresh=False):
        self.requests.append((group_ids, refresh))
        if self.failure:
            raise DeviceInventoryError(self.failure)
        return DeviceSnapshot(
            tuple(self.devices), utcnow(), group_ids, dict(self.failed), self.error
        )


class SourceAppTestCase(AppTestCase):
    """AppTestCase with a fake device source injected."""

    def setUp(self):
        self.source = FakeSource()
        self.notifier = RecordingNotifier()
        self.app = create_app(
            make_settings(), hasher=FakeHasher(), device_source=self.source
        )
        Base.metadata.create_all(self.app.state.engine)
        self.addCleanup(self.app.state.engine.dispose)
        self.session = self.app.state.session_factory()
        self.addCleanup(self.session.close)
        self.world = World(self.session)

    def link(self, org, group_id):
        self.session.add(OrgIntuneGroup(org_id=org.id, group_id=group_id))
        self.session.commit()


class ConnectivityPageTests(SourceAppTestCase):
    def setUp(self):
        super().setUp()
        w = self.world
        self.link(w.org_a, G_A)
        self.link(w.org_b, G_B)
        self.depot = add_location(self.session, "Depot", org=w.org_a)
        self.quiet = add_asset(self.session, "LAP-001", w.org_a, self.depot)
        self.fine = add_asset(self.session, "LAP-002", w.org_a, w.location)
        self.missing = add_asset(self.session, "LAP-003", w.org_a, w.location)
        self.moved = add_asset(self.session, "LAP-020", w.org_b, w.location)
        now = utcnow()
        self.source.devices = [
            IntuneDevice(
                "d1",
                "LAP-001",
                operating_system="macOS",
                last_check_in=now - timedelta(days=30),
                compliance="noncompliant",
                group_id=G_A,
            ),
            IntuneDevice(
                "d2", "lap-002", last_check_in=now - timedelta(hours=1), group_id=G_A
            ),
            # Org B's asset, but the device sits in Org A's group.
            IntuneDevice(
                "d20", "LAP-020", last_check_in=now - timedelta(hours=1), group_id=G_A
            ),
            IntuneDevice(
                "d9", "KIOSK-9", last_check_in=now - timedelta(days=2), group_id=G_B
            ),
        ]

    def test_manager_sees_orgs_and_locations_worst_first(self):
        response = self.browser("tech1").get(PAGE)
        self.assertEqual(response.status_code, 200)
        html = html_lib.unescape(response.text)
        self.assertLess(html.index(">Org A<"), html.index(">Org B<"))
        self.assertLess(html.index("Depot"), html.index("HQ Room 101"))
        self.assertIn(
            'aria-label="LAP-001 · Not seen · last check-in 4 weeks ago"', html
        )
        self.assertIn('aria-label="LAP-003 · Not in Intune"', html)
        self.assertIn("macOS · not compliant", html)
        self.assertIn("KIOSK-9", html)  # Org B's unmatched devices
        self.assertIn("in Org B's Intune groups", html)
        self.assertIn("Checked in within 24 hours; stale within 7 days", html)
        self.assertEqual(self.source.requests, [(frozenset({G_A, G_B}), False)])

    def test_wrong_org_is_flagged(self):
        browser = self.browser("tech1")
        html = html_lib.unescape(browser.get(PAGE).text)
        self.assertIn("wrong org: in Org A's Intune group", html)
        self.assertIn("Wrong org: in Org A's group", html)
        self.assertIn("cx-dot-flagged", html)
        only = html_lib.unescape(browser.get(f"{PAGE}?state=wrong_org").text)
        self.assertIn("LAP-020", only)
        self.assertNotIn("LAP-001", only)

    def test_org_filter(self):
        browser = self.browser("tech1")
        html = browser.get(f"{PAGE}?org={self.world.org_b.id}").text
        self.assertIn("LAP-020", html)
        self.assertNotIn("LAP-001", html)
        self.assertIn(f'href="{PAGE}?state=stale&amp;org={self.world.org_b.id}"', html)
        self.assertIn(f'<option value="{self.world.org_b.id}" selected>', html)
        self.assertEqual(browser.get(f"{PAGE}?org=junk").status_code, 200)

    def test_employees_are_refused(self):
        browser = self.browser("user1")
        self.assertEqual(browser.get(PAGE).status_code, 403)
        self.assertEqual(browser.post(f"{PAGE}/refresh").status_code, 403)
        self.assertEqual(self.source.requests, [])
        self.assertNotIn(PAGE, browser.get("/assets").text)

    def test_entry_point_on_the_asset_list(self):
        self.assertIn(f'href="{PAGE}"', self.browser("tech1").get("/assets").text)

    def test_route_is_not_taken_by_asset_detail(self):
        browser = self.browser("admin1")
        self.assertEqual(browser.get(PAGE).status_code, 200)
        self.assertEqual(browser.get(f"/assets/{self.quiet.id}").status_code, 200)

    def test_state_filter(self):
        browser = self.browser("tech1")
        html = browser.get(f"{PAGE}?state=not_in_intune").text
        self.assertIn("LAP-003", html)
        self.assertNotIn("LAP-001", html)
        self.assertNotIn("KIOSK-9", html)
        self.assertNotIn('class="cx-grid"', html)
        empty = browser.get(f"{PAGE}?state=stale").text
        self.assertIn("Nothing stale", empty)
        self.assertEqual(browser.get(f"{PAGE}?state=bogus").status_code, 200)

    def test_no_assets(self):
        for asset in (self.quiet, self.fine, self.missing, self.moved):
            self.session.delete(asset)
        self.session.commit()
        self.source.devices = []
        self.assertIn("No active assets", self.browser("tech1").get(PAGE).text)

    def test_unmapped_orgs_are_named(self):
        lab = add_org(self.session, "Lab", "LAB")
        add_asset(self.session, "LAB-1", lab, self.world.location)
        html = html_lib.unescape(self.browser("admin1").get(PAGE).text)
        self.assertIn("Not on the map: Lab has no Intune groups.", html)
        self.assertIn('<a href="/admin/orgs">Add them in Orgs</a>', html)

    def test_stale_data_warning(self):
        self.source.error = "Microsoft answered HTTP 503."
        html = self.browser("tech1").get(PAGE).text
        self.assertIn("The latest read failed: Microsoft answered HTTP 503.", html)
        self.assertIn("LAP-001", html)

    def test_failed_org_is_left_out_with_a_warning(self):
        self.source.failed = {G_B: "Microsoft answered HTTP 404."}
        html = html_lib.unescape(self.browser("tech1").get(PAGE).text)
        self.assertIn("Couldn't read Intune for Org B", html)
        self.assertIn("Microsoft answered HTTP 404.", html)
        self.assertNotIn(f'href="/assets/{self.moved.id}"', html)
        self.assertNotIn(f'id="cx-org-{self.world.org_b.id}"', html)

    def test_read_failure_without_data(self):
        self.source.failure = "Couldn't reach Microsoft Graph."
        html = html_lib.unescape(self.browser("tech1").get(PAGE).text)
        self.assertIn("Couldn't read devices from Intune", html)
        self.assertIn("Couldn't reach Microsoft Graph.", html)

    def test_refresh_needs_csrf_and_keeps_the_filters(self):
        browser = self.browser("tech1")
        browser.get(PAGE)
        self.assertEqual(browser.post(f"{PAGE}/refresh", csrf=False).status_code, 403)
        self.assertFalse(any(refresh for _, refresh in self.source.requests))
        org = self.world.org_b.id
        response = browser.post(f"{PAGE}/refresh", {"state": "stale", "org": org})
        self.assertEqual(
            (response.status_code, response.headers["location"]),
            (303, f"{PAGE}?state=stale&org={org}"),
        )
        self.assertTrue(self.source.requests[-1][1])
        response = browser.post(f"{PAGE}/refresh", {"state": "wrong_org"})
        self.assertEqual(response.headers["location"], f"{PAGE}?state=wrong_org")
        response = browser.post(f"{PAGE}/refresh", {"state": "nonsense"})
        self.assertEqual(response.headers["location"], PAGE)

    def test_refresh_survives_a_failure(self):
        self.source.failure = "down"
        browser = self.browser("tech1")
        browser.get(PAGE)
        self.assertEqual(browser.post(f"{PAGE}/refresh").status_code, 303)


class NoGroupsTests(SourceAppTestCase):
    def test_admin_is_sent_to_orgs(self):
        html = html_lib.unescape(self.browser("admin1").get(PAGE).text)
        self.assertIn("No org has Intune groups yet", html)
        self.assertIn('href="/admin/orgs"', html)
        self.assertNotIn(f"{PAGE}/refresh", html)

    def test_manager_is_told_who_sets_them_up(self):
        html = html_lib.unescape(self.browser("tech1").get(PAGE).text)
        self.assertIn("An administrator adds each org's Entra ID group IDs", html)


class NotConfiguredTests(AppTestCase):
    def test_explains_setup(self):
        browser = self.browser("tech1")
        html = html_lib.unescape(browser.get(PAGE).text)
        self.assertIn("Intune isn't connected", html)
        self.assertIn("ITHUB_GRAPH_TENANT_ID", html)
        self.assertNotIn("ITHUB_INTUNE_GROUP_ID", html)
        self.assertNotIn(f"{PAGE}/refresh", html)
        self.assertEqual(browser.post(f"{PAGE}/refresh").status_code, 303)

    def test_signed_out_redirects_to_login(self):
        response = Browser(self.app).get(PAGE)
        self.assertEqual(response.status_code, 303)


class OrgFormTests(AppTestCase):
    def test_admin_sets_groups_on_an_org(self):
        browser = self.browser("admin1")
        org = self.world.org_a
        page = browser.get(f"/admin/orgs/{org.id}/edit").text
        self.assertIn('name="intune_groups"', page)
        response = browser.post(
            f"/admin/orgs/{org.id}/edit",
            {"name": org.name, "code": org.code, "intune_groups": f"{G_A}\n{G_B}"},
        )
        self.assertEqual(response.status_code, 303)
        self.session.expire_all()
        saved = self.session.scalars(
            select(OrgIntuneGroup.group_id).where(OrgIntuneGroup.org_id == org.id)
        ).all()
        self.assertEqual(sorted(saved), sorted([G_A, G_B]))
        self.assertIn(G_B, browser.get(f"/admin/orgs/{org.id}/edit").text)
        self.assertIn("2 Intune groups", browser.get("/admin/orgs").text)

    def test_errors_are_shown_on_the_form(self):
        browser = self.browser("admin1")
        browser.get("/admin/orgs/new")
        response = browser.post(
            "/admin/orgs/new", {"name": "Lab", "code": "LAB", "intune_groups": "nope"}
        )
        self.assertEqual(response.status_code, 422)
        html = html_lib.unescape(response.text)
        self.assertIn("“nope” isn't a group object ID", html)

    def test_creating_with_groups(self):
        browser = self.browser("admin1")
        browser.get("/admin/orgs/new")
        response = browser.post(
            "/admin/orgs/new", {"name": "Lab", "code": "LAB", "intune_groups": G_A}
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("1 Intune group<", browser.get("/admin/orgs").text)


class FilterTests(unittest.TestCase):
    def test_relative_age_long(self):
        now = datetime(2026, 12, 3, 12, 0)
        cases = [
            (None, ""),
            (now, "just now"),
            (now + timedelta(minutes=5), "just now"),  # clock skew
            (now - timedelta(minutes=1), "1 minute ago"),
            (now - timedelta(minutes=59), "59 minutes ago"),
            (now - timedelta(hours=1), "1 hour ago"),
            (now - timedelta(days=6), "6 days ago"),
            (now - timedelta(days=15), "2 weeks ago"),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(relative_age_long(value, now), expected)

    def test_format_span(self):
        self.assertEqual(format_span(timedelta(hours=1)), "1 hour")
        self.assertEqual(format_span(timedelta(hours=24)), "24 hours")
        self.assertEqual(format_span(timedelta(hours=36)), "36 hours")
        self.assertEqual(format_span(timedelta(days=2)), "2 days")
        self.assertEqual(format_span(timedelta(hours=50)), "50 hours")


if __name__ == "__main__":
    unittest.main()
