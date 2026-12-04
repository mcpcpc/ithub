"""Tests for the pure domain layer (no database)."""

import unittest
from datetime import datetime

from ithub.domain import events
from ithub.domain.accounts import (
    normalize_username,
    validate_password,
    validate_username,
)
from ithub.domain.assets import AssetStatus, normalize_asset_tag, validate_asset_tag
from ithub.domain.metadata import (
    FieldDefinition,
    FieldType,
    MetadataValidationError,
    merge_custom_fields,
    normalize_mac,
    parse_choices,
    slugify_key,
    validate_choices,
    validate_field_key,
    validate_values,
)
from ithub.domain.policies import (
    asset_scope,
    can_manage_location,
    can_view_asset,
    can_view_request,
    location_fits_org,
)
from ithub.domain.requests import (
    ALLOWED_TRANSITIONS,
    InvalidTransitionError,
    RequestStatus,
    RequestType,
    available_transitions,
    transition,
    validate_request_fields,
)
from ithub.domain.roles import (
    ROLE_PERMISSIONS,
    Permission,
    Principal,
    Role,
    has_permission,
)


class PermissionMatrixTests(unittest.TestCase):
    """The RBAC matrix from the plan, checked cell by cell."""

    EXPECTED = {
        Permission.ASSET_VIEW: {Role.USER, Role.MANAGER, Role.ADMIN},
        Permission.ASSET_VIEW_ALL: {Role.MANAGER, Role.ADMIN},
        Permission.ASSET_WRITE: {Role.MANAGER, Role.ADMIN},
        Permission.ASSET_EXPORT: {Role.MANAGER, Role.ADMIN},
        Permission.LOCATION_MANAGE: {Role.MANAGER, Role.ADMIN},
        Permission.LOCATION_MANAGE_ALL: {Role.ADMIN},
        Permission.ORG_MANAGE: {Role.ADMIN},
        Permission.FIELD_MANAGE: {Role.ADMIN},
        Permission.REQUEST_SUBMIT: {Role.USER, Role.MANAGER, Role.ADMIN},
        Permission.REQUEST_MANAGE: {Role.MANAGER, Role.ADMIN},
        Permission.USER_MANAGE: {Role.ADMIN},
        Permission.AUDIT_VIEW: {Role.MANAGER, Role.ADMIN},
    }

    def test_every_permission_matches_matrix(self):
        for permission, roles in self.EXPECTED.items():
            for role in Role:
                with self.subTest(permission=permission, role=role):
                    self.assertEqual(has_permission(role, permission), role in roles)

    def test_matrix_covers_all_permissions(self):
        self.assertEqual(set(self.EXPECTED), set(Permission))

    def test_admin_is_superset_of_manager_and_manager_of_user(self):
        self.assertLess(ROLE_PERMISSIONS[Role.USER], ROLE_PERMISSIONS[Role.MANAGER])
        self.assertLess(ROLE_PERMISSIONS[Role.MANAGER], ROLE_PERMISSIONS[Role.ADMIN])

    def test_unknown_role_has_no_permissions(self):
        self.assertFalse(has_permission("superuser", Permission.ASSET_VIEW))

    def test_role_labels(self):
        self.assertEqual(Role.MANAGER.label, "Manager (IT technician)")

    def test_principal_can(self):
        self.assertTrue(Principal(1, Role.ADMIN).can(Permission.USER_MANAGE))
        self.assertFalse(Principal(1, Role.USER, 3).can(Permission.USER_MANAGE))


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.user = Principal(id=10, role=Role.USER, org_id=1)
        self.orgless = Principal(id=11, role=Role.USER, org_id=None)
        self.manager = Principal(id=20, role=Role.MANAGER)

    def test_staff_scope_is_unrestricted(self):
        self.assertTrue(asset_scope(self.manager).unrestricted)
        self.assertTrue(can_view_asset(self.manager, org_id=99, owner_id=None))

    def test_user_sees_own_org_assets(self):
        self.assertTrue(can_view_asset(self.user, org_id=1, owner_id=None))

    def test_user_sees_assets_they_own_in_other_orgs(self):
        self.assertTrue(can_view_asset(self.user, org_id=2, owner_id=10))

    def test_user_cannot_see_other_org_assets(self):
        self.assertFalse(can_view_asset(self.user, org_id=2, owner_id=None))
        self.assertFalse(can_view_asset(self.user, org_id=2, owner_id=99))

    def test_orgless_user_sees_only_owned_assets(self):
        self.assertFalse(can_view_asset(self.orgless, org_id=1, owner_id=None))
        self.assertTrue(can_view_asset(self.orgless, org_id=1, owner_id=11))

    def test_request_visibility(self):
        self.assertTrue(can_view_request(self.user, requester_id=10))
        self.assertFalse(can_view_request(self.user, requester_id=99))
        self.assertTrue(can_view_request(self.manager, requester_id=99))

    def test_location_fits_org(self):
        self.assertTrue(location_fits_org(None, 1))
        self.assertTrue(location_fits_org(1, 1))
        self.assertFalse(location_fits_org(2, 1))

    def test_location_management_scope(self):
        admin = Principal(id=1, role=Role.ADMIN)
        manager = Principal(id=2, role=Role.MANAGER, org_id=1)
        self.assertTrue(can_manage_location(admin, None))
        self.assertTrue(can_manage_location(admin, 2))
        self.assertTrue(can_manage_location(manager, 1))
        self.assertFalse(can_manage_location(manager, 2))
        self.assertFalse(can_manage_location(manager, None))
        self.assertFalse(can_manage_location(self.manager, None))  # no org
        self.assertFalse(can_manage_location(self.user, 1))


class MetadataTests(unittest.TestCase):
    def definitions(self):
        return [
            FieldDefinition("serial", "Serial", FieldType.TEXT, required=True),
            FieldDefinition("ram_gb", "RAM", FieldType.NUMBER),
            FieldDefinition("purchased", "Purchased", FieldType.DATE),
            FieldDefinition("encrypted", "Encrypted", FieldType.BOOLEAN),
            FieldDefinition(
                "tier", "Tier", FieldType.CHOICE, choices=("gold", "silver")
            ),
            FieldDefinition("mac", "MAC", FieldType.MAC_ADDRESS),
            FieldDefinition("ip", "IP", FieldType.IP_ADDRESS),
        ]

    def test_valid_values_are_normalized(self):
        values = validate_values(
            self.definitions(),
            {
                "serial": "  SN-1 ",
                "ram_gb": "16",
                "purchased": "2026-01-31",
                "encrypted": "on",
                "tier": "gold",
                "mac": "aa-bb-cc-dd-ee-ff",
                "ip": "10.0.0.5",
            },
        )
        self.assertEqual(
            values,
            {
                "serial": "SN-1",
                "ram_gb": 16,
                "purchased": "2026-01-31",
                "encrypted": True,
                "tier": "gold",
                "mac": "AA:BB:CC:DD:EE:FF",
                "ip": "10.0.0.5",
            },
        )

    def test_blank_optional_values_are_dropped_and_boolean_defaults_false(self):
        values = validate_values(self.definitions(), {"serial": "SN"})
        self.assertEqual(values, {"serial": "SN", "encrypted": False})

    def test_float_numbers(self):
        self.assertEqual(
            validate_values(self.definitions(), {"serial": "S", "ram_gb": "1.5"})[
                "ram_gb"
            ],
            1.5,
        )

    def test_every_error_is_reported(self):
        with self.assertRaises(MetadataValidationError) as ctx:
            validate_values(
                self.definitions(),
                {
                    "ram_gb": "lots",
                    "purchased": "31/01/2026",
                    "encrypted": "maybe",
                    "tier": "bronze",
                    "mac": "zz",
                    "ip": "999.1.1.1",
                },
            )
        self.assertEqual(
            set(ctx.exception.errors),
            {"serial", "ram_gb", "purchased", "encrypted", "tier", "mac", "ip"},
        )
        self.assertIn("serial", str(ctx.exception))

    def test_non_finite_numbers_rejected(self):
        for raw in ("nan", "inf", "-inf"):
            with self.subTest(raw=raw), self.assertRaises(MetadataValidationError):
                validate_values(
                    [FieldDefinition("n", "N", FieldType.NUMBER)], {"n": raw}
                )

    def test_text_length_limit(self):
        with self.assertRaises(MetadataValidationError):
            validate_values(
                [FieldDefinition("t", "T", FieldType.TEXT)], {"t": "x" * 501}
            )

    def test_mac_formats(self):
        for raw in ("aabb.ccdd.eeff", "AABBCCDDEEFF", "aa:bb:cc:dd:ee:ff"):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_mac(raw), "AA:BB:CC:DD:EE:FF")
        with self.assertRaises(ValueError):
            normalize_mac("AA:BB:CC:DD:EE")

    def test_merge_keeps_retired_field_values(self):
        merged = merge_custom_fields(
            {"old": "keep", "serial": "A"},
            {"serial": "B"},
            active_keys=["serial", "ram"],
        )
        self.assertEqual(merged, {"old": "keep", "serial": "B"})

    def test_merge_clears_active_fields_left_blank(self):
        self.assertEqual(
            merge_custom_fields({"serial": "A"}, {}, active_keys=["serial"]), {}
        )

    def test_keys_and_choices(self):
        self.assertEqual(slugify_key("MAC Address"), "mac_address")
        self.assertEqual(slugify_key("2nd NIC"), "f_2nd_nic")
        self.assertIsNone(validate_field_key("mac_address"))
        self.assertIsNotNone(validate_field_key("Bad Key"))
        self.assertEqual(parse_choices("a, b\nb,,c"), ("a", "b", "c"))
        self.assertIsNotNone(validate_choices(FieldType.CHOICE, ()))
        self.assertIsNotNone(
            validate_choices(FieldType.CHOICE, tuple(str(i) for i in range(101)))
        )
        self.assertIsNotNone(validate_choices(FieldType.TEXT, ("a",)))
        self.assertIsNone(validate_choices(FieldType.CHOICE, ("a",)))

    def test_field_type_labels(self):
        self.assertEqual(FieldType.MAC_ADDRESS.label, "MAC address")
        self.assertTrue(all(t.label for t in FieldType))


class RequestStateMachineTests(unittest.TestCase):
    def test_every_transition_for_each_actor(self):
        for current in RequestStatus:
            for target in RequestStatus:
                allowed = target in ALLOWED_TRANSITIONS[current]
                for is_manager, is_requester in (
                    (True, False),
                    (False, True),
                    (True, True),
                ):
                    with self.subTest(
                        current=current, target=target, m=is_manager, r=is_requester
                    ):
                        expected = allowed and (
                            is_requester
                            if target is RequestStatus.CANCELLED
                            else is_manager
                        )
                        try:
                            transition(
                                current,
                                target,
                                is_manager=is_manager,
                                is_requester=is_requester,
                            )
                        except InvalidTransitionError:
                            self.assertFalse(expected)
                        else:
                            self.assertTrue(expected)

    def test_terminal_states(self):
        self.assertTrue(RequestStatus.FULFILLED.is_terminal)
        self.assertFalse(RequestStatus.OPEN.is_terminal)

    def test_available_transitions_are_ordered(self):
        self.assertEqual(
            available_transitions(
                RequestStatus.OPEN, is_manager=True, is_requester=True
            ),
            [
                RequestStatus.IN_PROGRESS,
                RequestStatus.REJECTED,
                RequestStatus.CANCELLED,
            ],
        )
        self.assertEqual(
            available_transitions(
                RequestStatus.IN_PROGRESS, is_manager=False, is_requester=True
            ),
            [],
        )

    def test_request_field_rules(self):
        self.assertEqual(
            validate_request_fields(
                RequestType.NEW_ASSET,
                title="Need a laptop",
                asset_id=None,
                target_org_id=None,
                target_location_id=None,
            ),
            {},
        )
        errors = validate_request_fields(
            RequestType.TRANSFER,
            title=" ",
            asset_id=None,
            target_org_id=None,
            target_location_id=None,
        )
        self.assertEqual(set(errors), {"title", "asset_id", "target"})
        long_title = validate_request_fields(
            RequestType.OTHER,
            title="x" * 201,
            asset_id=None,
            target_org_id=None,
            target_location_id=None,
        )
        self.assertIn("title", long_title)

    def test_labels(self):
        self.assertEqual(RequestType.NEW_ASSET.label, "New asset")
        self.assertEqual(RequestStatus.IN_PROGRESS.label, "In progress")


class AccountAndAssetRuleTests(unittest.TestCase):
    def test_usernames(self):
        self.assertEqual(normalize_username("  Alice.B "), "alice.b")
        self.assertIsNone(validate_username("alice.b"))
        self.assertIsNotNone(validate_username("a"))
        self.assertIsNotNone(validate_username("has space"))

    def test_passwords(self):
        self.assertIsNone(validate_password("x" * 12))
        self.assertIsNotNone(validate_password("short"))
        self.assertIsNotNone(validate_password("x" * 257))
        self.assertIsNotNone(validate_password(" " * 12))

    def test_asset_tags(self):
        self.assertEqual(normalize_asset_tag("  it-00042 "), "IT-00042")
        self.assertEqual(normalize_asset_tag("a   b"), "A B")
        self.assertIsNone(validate_asset_tag("IT-00042"))
        self.assertIsNotNone(validate_asset_tag(""))
        self.assertIsNotNone(validate_asset_tag("-LEADING"))
        self.assertIsNotNone(validate_asset_tag("X" * 65))
        self.assertEqual(AssetStatus.IN_REPAIR.label, "In repair")


class EventSerializationTests(unittest.TestCase):
    def test_round_trip_every_registered_type(self):
        for name in events.registered_event_types():
            cls = events._REGISTRY[name]
            kwargs = {
                "entity_id": 5,
                "actor_id": 1,
                "changes": {"a": {"from": 1, "to": 2}},
            }
            if issubclass(cls, events.RequestEvent):
                kwargs.update(requester_id=7, assignee_id=8)
            with self.subTest(event=name):
                event = cls(**kwargs)
                event_type, payload = events.serialize(event)
                self.assertEqual(event_type, name)
                self.assertIsInstance(payload["occurred_at"], str)
                self.assertEqual(events.deserialize(event_type, payload), event)

    def test_events_have_ids_timestamps_and_entity_types(self):
        event = events.AssetCreated(entity_id=1, actor_id=None)
        self.assertEqual(len(event.event_id), 32)
        self.assertIsInstance(event.occurred_at, datetime)
        self.assertEqual(event.entity_type, "asset")
        self.assertNotEqual(
            event.event_id, events.AssetCreated(entity_id=1, actor_id=None).event_id
        )

    def test_unknown_event_type(self):
        with self.assertRaises(KeyError):
            events.deserialize("Nope", {})


if __name__ == "__main__":
    unittest.main()
