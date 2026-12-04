"""Unit tests for the pure connectivity rules: parse, classify, match and group."""

import unittest
from datetime import datetime, timedelta

from ithub.domain.connectivity import (
    MAX_GROUPS_PER_ORG,
    AssetRecord,
    ConnectivityState,
    IntuneDevice,
    MapFilter,
    Thresholds,
    build_connectivity_map,
    classify,
    is_guid,
    match_devices,
    parse_group_ids,
)

NOW = datetime(2026, 12, 3, 12, 0, 0)
LIMITS = Thresholds(fresh=timedelta(hours=24), stale=timedelta(days=7))
G1 = "620f4e42-17bf-41e0-af23-45c913e9d6bd"
G2 = "00000000-0000-4000-8000-000000000002"
ORGS = {1: "Finance", 2: "Field Services"}


def asset(asset_id, tag, location_id=1, ref="", location="Room 1", org=1):
    return AssetRecord(
        id=asset_id,
        tag=tag,
        name="Laptop",
        location_id=location_id,
        location_name=location,
        device_ref=ref,
        org_id=org,
        org_name=ORGS[org],
    )


def device(device_id, name, age=None, object_id="", org=1):
    return IntuneDevice(
        device_id=device_id,
        display_name=name,
        object_id=object_id,
        last_check_in=None if age is None else NOW - age,
        org_id=org,
        org_name=ORGS.get(org, ""),
    )


class GroupIdTests(unittest.TestCase):
    def test_parse_accepts_mixed_separators_and_dedupes(self):
        ids, error = parse_group_ids(f" {G1.upper()}\n{G2}, {G1} ;\n\n")
        self.assertIsNone(error)
        self.assertEqual(ids, [G1, G2])

    def test_parse_empty(self):
        self.assertEqual(parse_group_ids("   "), ([], None))

    def test_parse_rejects_non_guids(self):
        ids, error = parse_group_ids(f"{G1}\nFinance laptops")
        self.assertEqual(ids, [])
        self.assertIn("“Finance” isn't a group object ID", error)

    def test_parse_limits_the_count(self):
        many = "\n".join(
            f"00000000-0000-4000-8000-{n:012d}" for n in range(MAX_GROUPS_PER_ORG + 1)
        )
        self.assertIn("at most", parse_group_ids(many)[1])

    def test_is_guid(self):
        self.assertTrue(is_guid(G1.upper()))
        self.assertFalse(is_guid("../../me"))


class ClassifyTests(unittest.TestCase):
    def test_boundaries(self):
        cases = [
            (None, ConnectivityState.NOT_SEEN),
            (timedelta(0), ConnectivityState.CHECKED_IN),
            (timedelta(hours=24), ConnectivityState.CHECKED_IN),
            (timedelta(hours=24, seconds=1), ConnectivityState.STALE),
            (timedelta(days=7), ConnectivityState.STALE),
            (timedelta(days=7, seconds=1), ConnectivityState.NOT_SEEN),
            (timedelta(hours=-1), ConnectivityState.CHECKED_IN),  # clock skew
        ]
        for age, expected in cases:
            with self.subTest(age=age):
                last = None if age is None else NOW - age
                self.assertEqual(classify(last, NOW, LIMITS), expected)

    def test_thresholds_must_be_ordered(self):
        with self.assertRaises(ValueError):
            Thresholds(fresh=timedelta(days=2), stale=timedelta(days=1))
        with self.assertRaises(ValueError):
            Thresholds(fresh=timedelta(0))

    def test_labels(self):
        self.assertEqual(ConnectivityState.NOT_IN_INTUNE.label, "Not in Intune")
        self.assertEqual(ConnectivityState.CHECKED_IN.label, "Checked in")


class MatchTests(unittest.TestCase):
    def test_tag_matches_display_name_ignoring_case(self):
        result = match_devices([asset(1, "LAP-001")], [device("d1", "lap-001")])
        self.assertEqual(result.pairs[0][1].device_id, "d1")
        self.assertEqual(result.unmatched_devices, ())

    def test_explicit_ref_beats_tag_and_does_not_fall_back(self):
        linked = asset(1, "LAP-001", ref="  D2 ")
        broken = asset(2, "LAP-003", ref="missing")
        devices = [
            device("d1", "LAP-001"),
            device("d2", "OTHER"),
            device("d3", "LAP-003"),
        ]
        result = match_devices([linked, broken], devices)
        self.assertEqual(result.pairs[0][1].device_id, "d2")
        self.assertIsNone(result.pairs[1][1])
        self.assertEqual([d.device_id for d in result.unmatched_devices], ["d1", "d3"])

    def test_ref_can_be_the_object_id_in_any_org(self):
        result = match_devices(
            [asset(1, "X", ref="obj-9")],
            [device("d9", "Y", object_id="OBJ-9", org=2)],
        )
        self.assertEqual(result.pairs[0][1].device_id, "d9")

    def test_linked_device_is_not_taken_by_a_tag_match(self):
        # Asset 2 links the device whose name equals asset 1's tag.
        result = match_devices(
            [asset(1, "LAP-001"), asset(2, "LAP-002", ref="d1")],
            [device("d1", "LAP-001")],
        )
        self.assertIsNone(result.pairs[0][1])
        self.assertEqual(result.pairs[1][1].device_id, "d1")

    def test_duplicate_names_pick_the_freshest(self):
        old = device("old", "LAP-001", age=timedelta(days=40))
        never = device("never", "LAP-001")
        new = device("new", "LAP-001", age=timedelta(hours=1))
        result = match_devices([asset(1, "LAP-001")], [old, never, new])
        self.assertEqual(result.pairs[0][1].device_id, "new")
        self.assertEqual(
            {d.device_id for d in result.unmatched_devices}, {"old", "never"}
        )

    def test_own_org_beats_a_fresher_device_elsewhere(self):
        mine = device("mine", "LAP-001", age=timedelta(days=3), org=1)
        theirs = device("theirs", "LAP-001", age=timedelta(hours=1), org=2)
        result = match_devices([asset(1, "LAP-001", org=1)], [theirs, mine])
        self.assertEqual(result.pairs[0][1].device_id, "mine")

    def test_cross_org_match_only_after_every_own_org_match(self):
        # Asset 1 (org 1) could take org 2's device by name, but asset 2 owns
        # that name in org 2, so it must not be stolen in the first pass.
        result = match_devices(
            [asset(1, "LAP-9", org=1), asset(2, "lap-9", org=2)],
            [device("d", "LAP-9", org=2)],
        )
        self.assertIsNone(result.pairs[0][1])
        self.assertEqual(result.pairs[1][1].device_id, "d")

    def test_cross_org_match_when_the_own_org_has_none(self):
        result = match_devices(
            [asset(1, "LAP-001", org=1)], [device("d", "LAP-001", org=2)]
        )
        self.assertEqual(result.pairs[0][1].device_id, "d")

    def test_unmatched_devices_are_sorted_by_name(self):
        result = match_devices([], [device("2", "b"), device("1", "A")])
        self.assertEqual([d.display_name for d in result.unmatched_devices], ["A", "b"])


class MapTests(unittest.TestCase):
    def setUp(self):
        self.assets = [
            asset(1, "A-1", 1, location="Quiet room"),
            asset(2, "A-2", 1, location="Quiet room"),
            asset(3, "B-1", 2, location="Busy room"),
            asset(4, "B-2", 2, location="Busy room"),
            asset(5, "B-3", 2, location="Busy room"),
            asset(6, "C-1", 3, location="Alpha room"),
            asset(7, "F-1", 3, location="Alpha room", org=2),
            asset(8, "F-2", 3, location="Alpha room", org=2),
        ]
        self.devices = [
            device("1", "A-1", timedelta(hours=1)),
            device("2", "A-2", timedelta(hours=2)),
            device("3", "B-1", timedelta(hours=1)),
            device("4", "B-2", timedelta(days=30)),
            device("5", "B-3", timedelta(days=2)),
            device("6", "C-1", timedelta(hours=1)),
            device("7", "F-1", timedelta(hours=1), org=2),
            device("8", "F-2", timedelta(hours=1), org=1),  # in Finance's group
            device("9", "SPARE", timedelta(hours=1), org=2),
        ]

    def build(self, view=None):
        matches = match_devices(self.assets, self.devices)
        return build_connectivity_map(matches, NOW, LIMITS, view)

    def test_orgs_by_name_then_locations_worst_first(self):
        result = self.build()
        self.assertEqual(
            [o.org_name for o in result.orgs], ["Field Services", "Finance"]
        )
        finance = result.orgs[1]
        self.assertEqual(
            [g.location_name for g in finance.locations],
            ["Busy room", "Alpha room", "Quiet room"],
        )
        busy = finance.locations[0]
        self.assertEqual([i.asset.tag for i in busy.items], ["B-2", "B-3", "B-1"])
        self.assertTrue(busy.needs_attention)
        self.assertFalse(finance.locations[1].needs_attention)
        self.assertEqual(busy.total, 3)

    def test_wrong_org_is_flagged_and_counted(self):
        result = self.build()
        field = result.orgs[0]
        alpha = field.locations[0]
        self.assertEqual([i.asset.tag for i in alpha.items], ["F-2", "F-1"])
        self.assertTrue(alpha.items[0].wrong_org)
        self.assertTrue(alpha.items[0].needs_attention)
        self.assertFalse(alpha.items[1].needs_attention)
        self.assertEqual(alpha.wrong_org, 1)
        self.assertTrue(alpha.needs_attention)
        self.assertEqual(result.wrong_org, 1)

    def test_unmatched_devices_are_listed_under_their_org(self):
        result = self.build()
        self.assertEqual([d.device_id for d in result.orgs[0].unmatched_devices], ["9"])
        self.assertEqual(result.orgs[1].unmatched_devices, ())
        self.assertEqual(result.unmatched_count, 1)

    def test_an_org_with_only_unmatched_devices_is_shown(self):
        ORGS[3] = "Lab"
        self.addCleanup(ORGS.pop, 3)
        self.devices.append(device("x", "LONELY", org=3))
        result = build_connectivity_map(
            match_devices(self.assets, self.devices), NOW, LIMITS
        )
        self.assertIn("Lab", [o.org_name for o in result.orgs])

    def test_totals_and_not_in_intune(self):
        self.devices = [d for d in self.devices if d.device_id != "6"]
        result = self.build()
        self.assertEqual(result.total_assets, 8)
        self.assertEqual(
            dict(result.totals),
            {
                ConnectivityState.NOT_SEEN: 1,
                ConnectivityState.STALE: 1,
                ConnectivityState.NOT_IN_INTUNE: 1,
                ConnectivityState.CHECKED_IN: 5,
            },
        )

    def test_state_filter_drops_other_items_but_keeps_counts(self):
        result = self.build(MapFilter(state=ConnectivityState.STALE))
        self.assertEqual(len(result.orgs), 1)
        group = result.orgs[0].locations[0]
        self.assertEqual([i.asset.tag for i in group.items], ["B-3"])
        self.assertEqual(group.counts[ConnectivityState.CHECKED_IN], 1)
        self.assertEqual(result.totals[ConnectivityState.CHECKED_IN], 6)
        self.assertEqual(result.orgs[0].unmatched_devices, ())  # narrowed view

    def test_wrong_org_filter(self):
        result = self.build(MapFilter(wrong_org_only=True))
        items = [i for o in result.orgs for g in o.locations for i in g.items]
        self.assertEqual([i.asset.tag for i in items], ["F-2"])
        self.assertTrue(result.filter.narrowed)

    def test_org_filter_scopes_totals(self):
        result = self.build(MapFilter(org_id=2))
        self.assertEqual([o.org_name for o in result.orgs], ["Field Services"])
        self.assertEqual(result.total_assets, 2)
        self.assertEqual(result.orgs[0].unmatched_devices[0].device_id, "9")


if __name__ == "__main__":
    unittest.main()
