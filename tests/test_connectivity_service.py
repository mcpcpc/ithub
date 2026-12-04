"""Tests of the device cache, the connectivity service, org groups and settings."""

import unittest
from datetime import datetime, timedelta

from pydantic import ValidationError as SettingsError
from sqlalchemy import select

from ithub.db.models import OrgIntuneGroup, OutboxEvent
from ithub.domain.connectivity import (
    ConnectivityState,
    DeviceInventoryError,
    DeviceRead,
    IntuneDevice,
    MapFilter,
    Thresholds,
)
from ithub.main import intune_device_source
from ithub.services.common import PermissionDeniedError, ValidationError
from ithub.services.connectivity import (
    CachedDeviceSource,
    ConnectivityNotConfiguredError,
    ConnectivityService,
    DeviceSnapshot,
)
from ithub.services.orgs import OrgService
from tests.fixtures.support import (
    DbTestCase,
    add_asset,
    add_location,
    add_org,
    make_settings,
)

T0 = datetime(2026, 12, 3, 9, 0, 0)
G1 = "620f4e42-17bf-41e0-af23-45c913e9d6bd"
G2 = "00000000-0000-4000-8000-000000000002"
G3 = "00000000-0000-4000-8000-000000000003"


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


class FlakyFetch:
    """Returns a read of the requested groups or raises ``error``; counts calls."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.error: Exception | None = None
        self.failed: dict[str, str] = {}

    def __call__(self, group_ids):
        self.calls.append(list(group_ids))
        if self.error:
            raise self.error
        devices = tuple(IntuneDevice(f"d-{g}", "A", group_id=g) for g in group_ids)
        return DeviceRead(devices, dict(self.failed))


class CachedDeviceSourceTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.fetch = FlakyFetch()
        self.source = CachedDeviceSource(
            self.fetch,
            ttl=timedelta(minutes=5),
            min_interval=timedelta(minutes=1),
            clock=self.clock,
        )
        self.groups = frozenset({G2, G1})

    def advance(self, **kwargs):
        self.clock.now += timedelta(**kwargs)

    def test_serves_from_cache_until_the_ttl_passes(self):
        first = self.source.snapshot(self.groups)
        self.assertEqual((first.fetched_at, first.error), (T0, ""))
        self.assertEqual(first.group_ids, self.groups)
        self.assertEqual(self.fetch.calls, [[G2, G1]])  # sorted
        self.advance(minutes=4)
        self.assertIs(self.source.snapshot(self.groups), first)
        self.advance(minutes=1)
        self.assertEqual(self.source.snapshot(self.groups).fetched_at, self.clock.now)
        self.assertEqual(len(self.fetch.calls), 2)

    def test_refresh_is_limited_to_once_a_minute(self):
        self.source.snapshot(self.groups)
        self.source.snapshot(self.groups, refresh=True)
        self.assertEqual(len(self.fetch.calls), 1)
        self.advance(seconds=60)
        self.source.snapshot(self.groups, refresh=True)
        self.assertEqual(len(self.fetch.calls), 2)

    def test_changed_groups_are_read_straight_away(self):
        self.source.snapshot(self.groups)
        changed = self.source.snapshot(frozenset({G1}))
        self.assertEqual(changed.group_ids, frozenset({G1}))
        self.assertEqual(len(self.fetch.calls), 2)

    def test_partial_failures_are_kept_on_the_snapshot(self):
        self.fetch.failed = {G1: "HTTP 403."}
        snap = self.source.snapshot(self.groups)
        self.assertEqual(snap.failed_groups, {G1: "HTTP 403."})

    def test_failure_without_earlier_data_raises_and_backs_off(self):
        self.fetch.error = DeviceInventoryError("Graph is down.")
        with self.assertRaisesRegex(DeviceInventoryError, "Graph is down"):
            self.source.snapshot(self.groups)
        with self.assertRaisesRegex(DeviceInventoryError, "Graph is down"):
            self.source.snapshot(self.groups, refresh=True)
        self.assertEqual(len(self.fetch.calls), 1)

    def test_failure_keeps_the_last_good_devices(self):
        self.source.snapshot(self.groups)
        self.fetch.error = DeviceInventoryError("HTTP 503.")
        self.advance(minutes=6)
        stale = self.source.snapshot(self.groups)
        self.assertEqual((stale.fetched_at, stale.error), (T0, "HTTP 503."))
        self.assertEqual(len(stale.devices), 2)
        self.fetch.error = None
        self.advance(minutes=1)
        recovered = self.source.snapshot(self.groups)
        self.assertEqual((recovered.fetched_at, recovered.error), (self.clock.now, ""))

    def test_unexpected_errors_propagate(self):
        self.fetch.error = RuntimeError("bug")
        with self.assertRaises(RuntimeError):
            self.source.snapshot(self.groups)


class StaticSource:
    """Serves one fixed snapshot and records what it was asked for."""

    def __init__(self, devices=(), *, groups=(), failed=None, error=""):
        self.snap = DeviceSnapshot(
            tuple(devices), T0, frozenset(groups), dict(failed or {}), error
        )
        self.requests: list[tuple[frozenset, bool]] = []

    def snapshot(self, group_ids, *, refresh=False):
        self.requests.append((group_ids, refresh))
        return self.snap


def link(session, org, *group_ids):
    for group_id in group_ids:
        session.add(OrgIntuneGroup(org_id=org.id, group_id=group_id))
    session.commit()


class ConnectivityServiceTests(DbTestCase):
    def service(self, user, source, **kwargs):
        return ConnectivityService(
            self.session,
            self.world.principal(user),
            source,
            thresholds=Thresholds(),
            clock=lambda: T0,
            **kwargs,
        )

    def test_staff_only(self):
        source = StaticSource()
        for user in (self.world.user_a, self.world.user_b):
            with self.assertRaises(PermissionDeniedError):
                self.service(user, source).report()
            with self.assertRaises(PermissionDeniedError):
                self.service(user, source).refresh()
        self.assertEqual(source.requests, [])

    def test_not_configured(self):
        with self.assertRaises(ConnectivityNotConfiguredError):
            self.service(self.world.manager, None).report()

    def test_no_groups_yet(self):
        w = self.world
        add_asset(self.session, "LAP-001", w.org_a, w.location)
        source = StaticSource()
        report = self.service(w.admin, source).report()
        self.assertFalse(report.has_groups)
        self.assertEqual(report.unmapped_orgs, ("Org A",))
        self.assertIsNone(report.fetched_at)
        self.assertEqual(source.requests, [])
        self.service(w.admin, source).refresh()
        self.assertEqual(source.requests, [])

    def test_report_matches_within_orgs_and_flags_wrong_org(self):
        w = self.world
        org_c = add_org(self.session, "Org C", "ORGC")
        office = add_location(self.session, "Office 2", org=w.org_b)
        link(self.session, w.org_a, G1)
        link(self.session, w.org_b, G2)
        add_asset(self.session, "LAP-001", w.org_a, w.location)
        add_asset(self.session, "LAP-002", w.org_b, office, custom={"intune": "X9"})
        add_asset(self.session, "LAP-003", w.org_a, w.location, status="retired")
        add_asset(self.session, "LAP-004", w.org_a, w.location, custom={"intune": 5})
        add_asset(self.session, "LAP-005", w.org_b, office)
        add_asset(self.session, "LAP-006", org_c, w.location)  # org without groups
        source = StaticSource(
            [
                IntuneDevice(
                    "d1", "lap-001", last_check_in=T0 - timedelta(hours=1), group_id=G1
                ),
                IntuneDevice(
                    "x9", "OTHER", last_check_in=T0 - timedelta(days=3), group_id=G2
                ),
                IntuneDevice("d3", "LAP-003", last_check_in=T0, group_id=G1),
                IntuneDevice("d5", "LAP-005", last_check_in=T0, group_id=G1),
                IntuneDevice("d5", "LAP-005", last_check_in=T0, group_id=G2),  # dup
                IntuneDevice("gone", "LAP-006", group_id=G3),  # unlinked group
            ],
            groups={G1, G2},
            error="HTTP 503.",
        )
        report = self.service(w.admin, source, device_id_field=" intune ").report()
        self.assertEqual(source.requests, [(frozenset({G1, G2}), False)])
        self.assertEqual((report.error, report.fetched_at), ("HTTP 503.", T0))
        self.assertEqual(report.unmapped_orgs, ("Org C",))
        self.assertEqual([o.name for o in report.org_choices], ["Org A", "Org B"])
        cmap = report.map
        self.assertEqual(cmap.total_assets, 4)  # retired and unmapped left out
        by_tag = {
            i.asset.tag: i for o in cmap.orgs for g in o.locations for i in g.items
        }
        self.assertEqual(by_tag["LAP-001"].state, ConnectivityState.CHECKED_IN)
        self.assertEqual(by_tag["LAP-002"].state, ConnectivityState.STALE)
        # A non-text field value isn't a device ID, so the tag is used.
        self.assertEqual(by_tag["LAP-004"].state, ConnectivityState.NOT_IN_INTUNE)
        # The first copy (read from Org A's group) wins: Org B's asset is flagged.
        self.assertTrue(by_tag["LAP-005"].wrong_org)
        self.assertEqual(by_tag["LAP-005"].device.org_name, "Org A")
        org_a = next(o for o in cmap.orgs if o.org_name == "Org A")
        self.assertEqual([d.device_id for d in org_a.unmatched_devices], ["d3"])

    def test_failed_and_unread_groups_leave_their_org_out(self):
        w = self.world
        org_c = add_org(self.session, "Org C", "ORGC")
        link(self.session, w.org_a, G1)
        link(self.session, w.org_b, G2)
        link(self.session, org_c, G3)
        for tag, org in (("A-1", w.org_a), ("B-1", w.org_b), ("C-1", org_c)):
            add_asset(self.session, tag, org, w.location)
        source = StaticSource(
            [
                IntuneDevice("a", "A-1", group_id=G1),
                IntuneDevice("b", "B-1", group_id=G2),
            ],
            groups={G1, G2},  # G3 was linked after this read
            failed={G2: "Microsoft answered HTTP 404."},
        )
        report = self.service(w.manager, source).report(MapFilter())
        self.assertEqual(
            report.failed_orgs,
            (("Org B", "Microsoft answered HTTP 404."), ("Org C", "Not read yet.")),
        )
        self.assertEqual([o.org_name for o in report.map.orgs], ["Org A"])

    def test_refresh_asks_the_source(self):
        link(self.session, self.world.org_a, G1)
        source = StaticSource()
        self.service(self.world.manager, source).refresh()
        self.assertEqual(source.requests, [(frozenset({G1}), True)])


class OrgGroupTests(DbTestCase):
    def setUp(self):
        super().setUp()
        self.orgs = OrgService(self.session, self.world.principal(self.world.admin))

    def events(self):
        return list(self.session.scalars(select(OutboxEvent).order_by(OutboxEvent.id)))

    def test_create_with_groups(self):
        org = self.orgs.create(name="Lab", code="LAB", intune_groups=f"{G2}\n{G1}")
        self.assertEqual(self.orgs.group_ids(org), sorted([G1, G2]))
        self.assertEqual(
            self.events()[-1].payload["changes"]["intune_groups"], sorted([G1, G2])
        )

    def test_update_replaces_groups_and_records_the_change(self):
        org = self.world.org_a
        self.orgs.update(
            org.id, name=org.name, code=org.code, intune_groups=f"{G1} {G2}"
        )
        self.orgs.update(
            org.id, name=org.name, code=org.code, intune_groups=f"{G2},{G3}"
        )
        self.assertEqual(self.orgs.group_ids(org), [G2, G3])
        change = self.events()[-1].payload["changes"]["intune_groups"]
        self.assertEqual(change, {"from": sorted([G1, G2]), "to": [G2, G3]})

    def test_update_without_groups_keeps_them(self):
        org = self.world.org_a
        link(self.session, org, G1)
        before = len(self.events())
        self.orgs.update(org.id, name="Org A2", code=org.code)
        self.assertEqual(self.orgs.group_ids(org), [G1])
        changes = self.events()[-1].payload["changes"]
        self.assertEqual(len(self.events()), before + 1)
        self.assertNotIn("intune_groups", changes)

    def test_a_group_belongs_to_one_org(self):
        link(self.session, self.world.org_b, G1)
        org = self.world.org_a
        with self.assertRaises(ValidationError) as ctx:
            self.orgs.update(org.id, name=org.name, code=org.code, intune_groups=G1)
        self.assertIn("already belongs to Org B", ctx.exception.errors["intune_groups"])
        with self.assertRaises(ValidationError):
            self.orgs.create(name="Lab", code="LAB", intune_groups=G1.upper())
        # An org may keep its own group when saving.
        self.orgs.update(
            self.world.org_b.id, name="Org B", code="ORGB", intune_groups=G1
        )

    def test_invalid_ids(self):
        org = self.world.org_a
        with self.assertRaises(ValidationError) as ctx:
            self.orgs.update(org.id, name=org.name, code=org.code, intune_groups="nope")
        self.assertIn("isn't a group object ID", ctx.exception.errors["intune_groups"])


class SettingsTests(unittest.TestCase):
    CONFIGURED = {
        "graph_tenant_id": "tenant.example",
        "graph_client_id": "client",
        "graph_client_secret": "secret",
    }

    def test_graph_configured_needs_all_three(self):
        self.assertTrue(make_settings(**self.CONFIGURED).graph_configured)
        for key in self.CONFIGURED:
            with self.subTest(missing=key):
                blank = "" if key == "graph_client_secret" else "  "
                values = {**self.CONFIGURED, key: blank}
                self.assertFalse(make_settings(**values).graph_configured)
        self.assertFalse(make_settings().graph_configured)

    def test_stale_must_be_longer_than_fresh(self):
        with self.assertRaises(SettingsError):
            make_settings(intune_fresh_hours=48, intune_stale_days=2)
        make_settings(intune_fresh_hours=47, intune_stale_days=2)

    def test_device_source_wiring(self):
        self.assertIsNone(intune_device_source(make_settings()))
        source = intune_device_source(make_settings(**self.CONFIGURED))
        self.assertIsInstance(source, CachedDeviceSource)


if __name__ == "__main__":
    unittest.main()
