"""Tests for application services on an in-memory database."""

import unittest

from sqlalchemy import select

from ithub.db.models import MetadataField, OutboxEvent, User
from ithub.domain.events import DomainEvent
from ithub.domain.roles import Principal, Role
from ithub.events.bus import InProcessEventBus
from ithub.events.handlers import AuditLogHandler
from ithub.events.outbox import OutboxDispatcher
from ithub.services.assets import AssetFilters, AssetInput, AssetService
from ithub.services.audit import AuditService, entity_history, reference_labels
from ithub.services.common import (
    ConflictError,
    NotFoundError,
    Page,
    PermissionDeniedError,
    ValidationError,
    diff,
)
from ithub.services.locations import LocationService
from ithub.services.metadata_fields import MetadataFieldService
from ithub.services.orgs import OrgService
from ithub.services.requests import (
    RequestFilters,
    RequestInput,
    RequestScope,
    RequestService,
)
from ithub.services.users import (
    AuthService,
    UserInput,
    UserService,
    create_admin_account,
)
from tests.fixtures.support import (
    DEFAULT_PASSWORD,
    DbTestCase,
    FakeHasher,
    add_asset,
    add_field,
    add_location,
    add_org,
    add_user,
)


class ServiceTestCase(DbTestCase):
    def p(self, user: User) -> Principal:
        return self.world.principal(user)

    def events(self) -> list[str]:
        return [
            row.event_type
            for row in self.session.scalars(
                select(OutboxEvent).order_by(OutboxEvent.id)
            )
        ]


class CommonTests(unittest.TestCase):
    def test_page_math(self):
        page = Page(items=[1], total=101, page=2, per_page=50)
        self.assertEqual(page.pages, 3)
        self.assertTrue(page.has_prev)
        self.assertTrue(page.has_next)
        self.assertEqual(Page(items=[], total=0, page=1, per_page=50).pages, 1)

    def test_diff(self):
        self.assertEqual(
            diff({"a": 1, "b": 2}, {"a": 1, "b": 3, "c": 4}),
            {
                "b": {"from": 2, "to": 3},
                "c": {"from": None, "to": 4},
            },
        )


class OrgServiceTests(ServiceTestCase):
    def test_admin_creates_updates_and_deactivates(self):
        service = OrgService(self.session, self.p(self.world.admin))
        org = service.create(name=" Finance ", code="fin")
        self.assertEqual((org.name, org.code), ("Finance", "FIN"))
        service.update(org.id, name="Finance & Ops", code="FIN")
        service.update(org.id, name="Finance & Ops", code="FIN")  # no-op, no event
        service.set_active(org.id, False)
        service.set_active(org.id, False)  # no-op
        self.assertNotIn(org, service.list())
        self.assertIn(org, service.list(include_inactive=True))
        self.assertEqual(self.events(), ["OrgCreated", "OrgUpdated", "OrgUpdated"])

    def test_validation(self):
        service = OrgService(self.session, self.p(self.world.admin))
        with self.assertRaises(ValidationError) as ctx:
            service.create(name="Org A", code="ORGB")
        self.assertEqual(set(ctx.exception.errors), {"name", "code"})
        with self.assertRaises(ValidationError) as ctx:
            service.create(name="", code="")
        self.assertEqual(set(ctx.exception.errors), {"name", "code"})
        with self.assertRaises(NotFoundError):
            service.get(999)

    def test_managers_cannot_manage_orgs(self):
        service = OrgService(self.session, self.p(self.world.manager))
        with self.assertRaises(PermissionDeniedError):
            service.create(name="X", code="X")
        with self.assertRaises(PermissionDeniedError):
            service.set_active(self.world.org_a.id, False)


class LocationServiceTests(ServiceTestCase):
    def test_manager_maintains_locations(self):
        service = LocationService(self.session, self.p(self.world.manager))
        org_a = self.world.org_a.id
        location = service.create(
            name="Branch Office", site="Branch", building="B", room="2", org_id=org_a
        )
        service.update(
            location.id,
            name="Branch Office",
            site="Branch",
            building="B",
            room="3",
            org_id=org_a,
        )
        service.set_active(location.id, False)
        self.assertNotIn(location, service.list())
        self.assertEqual(
            self.events(), ["LocationCreated", "LocationUpdated", "LocationUpdated"]
        )

    def test_duplicate_and_blank_names(self):
        service = LocationService(self.session, self.p(self.world.manager))
        org_a = self.world.org_a.id
        with self.assertRaises(ValidationError):
            service.create(name="hq room 101", org_id=org_a)  # clashes with shared
        with self.assertRaises(ValidationError):
            service.create(name="  ", org_id=org_a)

    def test_users_cannot_manage_locations(self):
        with self.assertRaises(PermissionDeniedError):
            LocationService(self.session, self.p(self.world.user_a)).create(name="X")

    def test_managers_only_change_their_own_org(self):
        manager = LocationService(self.session, self.p(self.world.manager))
        shared = self.world.location
        other = add_location(self.session, "B Lab", org=self.world.org_b)
        org_a, org_b = self.world.org_a.id, self.world.org_b.id
        denied = [
            lambda: manager.create(name="Shared X"),
            lambda: manager.create(name="B X", org_id=org_b),
            lambda: manager.update(shared.id, name="Renamed", org_id=None),
            lambda: manager.update(shared.id, name="Taken over", org_id=org_a),
            lambda: manager.update(other.id, name="B Lab", org_id=org_b),
            lambda: manager.set_active(shared.id, False),
            lambda: manager.set_active(other.id, False),
            lambda: manager.get_editable(other.id),
        ]
        for attempt in denied:
            with (
                self.subTest(attempt=attempt),
                self.assertRaises(PermissionDeniedError),
            ):
                attempt()
        mine = manager.create(name="A Lab", org_id=org_a)
        with self.assertRaises(PermissionDeniedError):
            manager.update(mine.id, name="A Lab", org_id=None)  # can't make it shared
        self.assertTrue(manager.can_add())
        self.assertEqual([o.id for o in manager.assignable_orgs()], [org_a])

    def test_manager_without_org_cannot_add(self):
        orgless = add_user(self.session, "tech2", Role.MANAGER)
        service = LocationService(self.session, self.p(orgless))
        self.assertFalse(service.can_add())
        self.assertEqual(service.assignable_orgs(), [])
        self.assertEqual([loc.name for loc in service.maintained()], ["HQ Room 101"])
        with self.assertRaises(PermissionDeniedError):
            service.create(name="Nowhere")

    def test_lists_by_org(self):
        add_location(self.session, "A Lab", org=self.world.org_a)
        add_location(self.session, "B Lab", org=self.world.org_b)
        add_location(self.session, "A Old", active=False, org=self.world.org_a)
        manager = LocationService(self.session, self.p(self.world.manager))
        admin = LocationService(self.session, self.p(self.world.admin))

        def names(rows):
            return [row.name for row in rows]

        self.assertEqual(
            names(manager.for_org(self.world.org_a.id)), ["A Lab", "HQ Room 101"]
        )
        self.assertEqual(
            names(manager.for_org(self.world.org_a.id, include_inactive=True)),
            ["A Lab", "A Old", "HQ Room 101"],
        )
        self.assertEqual(len(manager.for_org(None)), 3)
        self.assertEqual(names(manager.maintained()), ["A Lab", "A Old", "HQ Room 101"])
        self.assertEqual(len(admin.maintained()), 4)
        self.assertEqual(len(admin.assignable_orgs()), 2)

    def test_options_keep_a_fitting_current_location(self):
        old = add_location(self.session, "A Old", active=False, org=self.world.org_a)
        service = LocationService(self.session, self.p(self.world.manager))
        org_a, org_b = self.world.org_a.id, self.world.org_b.id
        self.assertNotIn(old, service.options(org_a))
        self.assertIn(old, service.options(org_a, keep=old.id))
        self.assertNotIn(old, service.options(org_b, keep=old.id))
        self.assertIn(old, service.options(None, keep=old.id))
        self.assertEqual(len(service.options(org_a, keep=999)), 1)

    def test_names_are_unique_per_org_and_against_shared(self):
        admin = LocationService(self.session, self.p(self.world.admin))
        org_a, org_b = self.world.org_a.id, self.world.org_b.id
        admin.create(name="Server Room", org_id=org_a)
        admin.create(name="server room", org_id=org_b)  # another org: fine
        with self.assertRaises(ValidationError) as caught:
            admin.create(name="SERVER ROOM", org_id=org_a)
        self.assertIn("name", caught.exception.errors)
        with self.assertRaises(ValidationError):
            admin.create(name="Server Room")  # shared would repeat in A and B

    def test_admin_shares_and_moves_locations(self):
        admin = LocationService(self.session, self.p(self.world.admin))
        org_a, org_b = self.world.org_a.id, self.world.org_b.id
        location = admin.create(name="Annex", org_id=org_a)
        add_asset(self.session, "A-9", self.world.org_a, location)
        with self.assertRaises(ValidationError) as caught:
            admin.update(location.id, name="Annex", org_id=org_b)
        self.assertIn("1 asset from other orgs", caught.exception.errors["org_id"])
        shared = admin.update(location.id, name="Annex", org_id=None)
        self.assertIsNone(shared.org_id)
        moved = admin.update(location.id, name="Annex", org_id=org_a)
        self.assertEqual(moved.org_id, org_a)

    def test_inactive_or_unknown_org_is_rejected(self):
        admin = LocationService(self.session, self.p(self.world.admin))
        closed = add_org(self.session, "Closed", "CLSD", active=False)
        for org_id in (closed.id, 999):
            with self.subTest(org_id=org_id), self.assertRaises(ValidationError):
                admin.create(name="Somewhere", org_id=org_id)


class MetadataFieldServiceTests(ServiceTestCase):
    def test_admin_defines_and_edits_fields(self):
        service = MetadataFieldService(self.session, self.p(self.world.admin))
        field = service.create(
            label="MAC Address", field_type="mac_address", required=True
        )
        self.assertEqual(field.key, "mac_address")
        choice = service.create(
            label="Tier", field_type="choice", choices=("gold", "silver")
        )
        service.update(
            choice.id,
            label="Support tier",
            required=False,
            choices=("gold",),
            sort_order=2,
        )
        service.set_active(field.id, False)
        self.assertEqual([d.key for d in service.active_definitions()], ["tier"])
        self.assertEqual(
            self.events(),
            [
                "MetadataFieldDefined",
                "MetadataFieldDefined",
                "MetadataFieldUpdated",
                "MetadataFieldUpdated",
            ],
        )

    def test_validation(self):
        service = MetadataFieldService(self.session, self.p(self.world.admin))
        service.create(label="Serial", field_type="text")
        with self.assertRaises(ValidationError) as ctx:
            service.create(label="Serial", field_type="nope")
        self.assertEqual(set(ctx.exception.errors), {"key", "field_type"})
        with self.assertRaises(ValidationError) as ctx:
            service.create(label="", key="Bad Key!", field_type="choice")
        self.assertIn("label", ctx.exception.errors)
        with self.assertRaises(ValidationError):
            service.create(label="Tier", field_type="choice")
        text = service.create(label="Notes", field_type="text")
        with self.assertRaises(ValidationError):
            service.update(text.id, label="", required=False, choices=("a",))

    def test_key_and_type_are_immutable(self):
        service = MetadataFieldService(self.session, self.p(self.world.admin))
        field = service.create(label="Serial", field_type="text")
        service.update(field.id, label="Serial number", required=True)
        self.assertEqual((field.key, field.field_type), ("serial", "text"))

    def test_managers_cannot_define_fields(self):
        service = MetadataFieldService(self.session, self.p(self.world.manager))
        with self.assertRaises(PermissionDeniedError):
            service.create(label="X", field_type="text")
        self.assertEqual(service.list(), [])


class UserServiceTests(ServiceTestCase):
    def service(self, user=None):
        return UserService(self.session, self.p(user or self.world.admin), FakeHasher())

    def test_create_update_deactivate_and_reset(self):
        service = self.service()
        user = service.create(
            username=" New.User ",
            password="a sufficiently long one",
            data=UserInput("New User", "new@example.test", "user", self.world.org_a.id),
        )
        self.assertEqual(user.username, "new.user")
        service.update(
            user.id, UserInput("Renamed", "new@example.test", "manager", None)
        )
        service.set_active(user.id, False)
        service.reset_password(user.id, "another long password")
        self.assertEqual(
            self.events(),
            ["UserCreated", "UserUpdated", "UserUpdated", "UserPasswordChanged"],
        )
        created = self.session.scalars(select(OutboxEvent)).first().payload["changes"]
        self.assertNotIn("email", created)
        updated = (
            self.session.scalars(select(OutboxEvent).offset(1))
            .first()
            .payload["changes"]
        )
        self.assertEqual(updated["display_name"], {"changed": True})
        self.assertNotIn("Renamed", str(updated))

    def test_validation(self):
        service = self.service()
        with self.assertRaises(ValidationError) as ctx:
            service.create(
                username="admin1",
                password="short",
                data=UserInput("", "nope", "user", None),
            )
        self.assertEqual(
            set(ctx.exception.errors),
            {"username", "password", "display_name", "email", "org_id"},
        )
        with self.assertRaises(ValidationError) as ctx:
            service.create(
                username="x",
                password="long enough pass",
                data=UserInput("X", "", "god", None),
            )
        self.assertEqual(set(ctx.exception.errors), {"username", "role"})
        inactive = add_org(self.session, "Closed", "CLS", active=False)
        with self.assertRaises(ValidationError):
            service.create(
                username="valid",
                password="long enough pass",
                data=UserInput("X", "", "user", inactive.id),
            )

    def test_admin_cannot_demote_or_deactivate_self(self):
        service = self.service()
        admin = self.world.admin
        with self.assertRaises(ValidationError):
            service.update(
                admin.id, UserInput("Admin", "", "user", self.world.org_a.id)
            )
        with self.assertRaises(ValidationError):
            service.set_active(admin.id, False)

    def test_change_own_password(self):
        service = self.service(self.world.user_a)
        with self.assertRaises(ValidationError):
            service.change_own_password("wrong password", "new long password")
        service.change_own_password(DEFAULT_PASSWORD, "new long password")
        self.assertTrue(
            FakeHasher().verify(self.world.user_a.password_hash, "new long password")
        )

    def test_lists(self):
        self.assertEqual(len(self.service().list()), 4)
        self.assertEqual(len(self.service().list(include_inactive=False)), 4)
        technicians = self.service(self.world.manager).list_technicians()
        self.assertEqual({u.username for u in technicians}, {"admin1", "tech1"})
        self.assertEqual(len(self.service(self.world.manager).list_assignable()), 4)

    def test_non_admins_are_denied(self):
        service = self.service(self.world.manager)
        with self.assertRaises(PermissionDeniedError):
            service.list()
        with self.assertRaises(PermissionDeniedError):
            service.get(self.world.user_a.id)
        with self.assertRaises(PermissionDeniedError):
            self.service(self.world.user_a).list_technicians()

    def test_get_missing(self):
        with self.assertRaises(NotFoundError):
            self.service().get(999)


class AuthServiceTests(ServiceTestCase):
    def test_authenticate(self):
        auth = AuthService(self.session, FakeHasher())
        self.assertEqual(
            auth.authenticate(" USER1 ", DEFAULT_PASSWORD), self.world.user_a
        )
        self.assertIsNone(auth.authenticate("user1", "wrong password"))
        self.assertIsNone(auth.authenticate("ghost", DEFAULT_PASSWORD))

    def test_inactive_users_cannot_sign_in(self):
        self.world.user_a.active = False
        self.session.commit()
        auth = AuthService(self.session, FakeHasher())
        self.assertIsNone(auth.authenticate("user1", DEFAULT_PASSWORD))

    def test_outdated_hash_is_upgraded(self):
        hasher = FakeHasher()
        hasher.needs_rehash = lambda _h: True
        AuthService(self.session, hasher).authenticate("user1", DEFAULT_PASSWORD)
        self.assertEqual(self.world.user_a.password_hash, f"fake${DEFAULT_PASSWORD}")

    def test_bootstrap_admin(self):
        user = create_admin_account(
            self.session,
            FakeHasher(),
            username="root",
            display_name="Root",
            password="long enough pass",
        )
        self.assertEqual(user.role, Role.ADMIN)
        with self.assertRaises(ValidationError) as ctx:
            create_admin_account(
                self.session,
                FakeHasher(),
                username="root",
                display_name=" ",
                password="x",
            )
        self.assertEqual(
            set(ctx.exception.errors), {"username", "password", "display_name"}
        )


class AssetServiceTests(ServiceTestCase):
    def setUp(self):
        super().setUp()
        add_field(self.session, "mac", "mac_address", required=True)
        add_field(self.session, "serial", "text")

    def service(self, user=None):
        return AssetService(self.session, self.p(user or self.world.manager))

    def data(self, **overrides) -> AssetInput:
        values = {
            "asset_tag": " it-0001 ",
            "name": "Laptop",
            "status": "deployed",
            "org_id": self.world.org_a.id,
            "location_id": self.world.location.id,
            "owner_id": self.world.user_a.id,
            "custom_fields": {"mac": "aabbccddeeff", "serial": "SN1"},
        }
        values.update(overrides)
        return AssetInput(**values)

    def test_create_normalizes_and_records_event(self):
        asset = self.service().create(self.data())
        self.assertEqual(asset.asset_tag, "IT-0001")
        self.assertEqual(
            asset.custom_fields, {"mac": "AA:BB:CC:DD:EE:FF", "serial": "SN1"}
        )
        self.assertEqual(asset.version, 1)
        self.assertEqual(self.events(), ["AssetCreated"])

    def test_create_validation(self):
        self.service().create(self.data())
        inactive_location = add_location(self.session, "Old", active=False)
        with self.assertRaises(ValidationError) as ctx:
            self.service().create(
                self.data(
                    asset_tag="it-0001",
                    status="lost",
                    org_id=None,
                    location_id=inactive_location.id,
                    owner_id=999,
                    custom_fields={"mac": "nope"},
                )
            )
        self.assertEqual(
            set(ctx.exception.errors),
            {"asset_tag", "status", "org_id", "location_id", "owner_id", "cf_mac"},
        )
        with self.assertRaises(ValidationError):
            self.service().create(self.data(asset_tag=""))

    def test_users_cannot_write(self):
        with self.assertRaises(PermissionDeniedError):
            self.service(self.world.user_a).create(self.data())

    def test_update_records_diff_and_bumps_version(self):
        service = self.service()
        asset = service.create(self.data())
        updated = service.update(
            asset.id,
            self.data(status="in_repair", custom_fields={"mac": "AA:BB:CC:DD:EE:FF"}),
            expected_version=1,
        )
        self.assertEqual(updated.version, 2)
        event = self.session.scalars(
            select(OutboxEvent).order_by(OutboxEvent.id.desc())
        ).first()
        self.assertEqual(
            event.payload["changes"],
            {
                "custom.serial": {"from": "SN1", "to": None},
                "status": {"from": "deployed", "to": "in_repair"},
            },
        )
        same = service.update(
            asset.id,
            self.data(status="in_repair", custom_fields={"mac": "AA:BB:CC:DD:EE:FF"}),
            expected_version=2,
        )
        self.assertEqual(same.version, 2)

    def test_stale_version_conflicts(self):
        service = self.service()
        asset = service.create(self.data())
        service.update(asset.id, self.data(name="Renamed"), expected_version=1)
        with self.assertRaises(ConflictError):
            service.update(asset.id, self.data(name="Lost update"), expected_version=1)

    def test_concurrent_write_raises_conflict(self):
        asset = self.service().create(self.data())
        other_session = self.session_factory()
        self.addCleanup(other_session.close)
        other = AssetService(other_session, self.p(self.world.manager))
        other.update(asset.id, self.data(name="Theirs"), expected_version=1)
        # Our session still believes version 1; the DB-level version check catches it.
        with self.assertRaises(ConflictError):
            self.service().update(asset.id, self.data(name="Ours"), expected_version=1)

    def test_retired_field_values_survive_edits(self):
        service = self.service()
        asset = service.create(self.data())
        serial = self.session.scalars(
            select(MetadataField).where(MetadataField.key == "serial")
        ).one()
        MetadataFieldService(self.session, self.p(self.world.admin)).set_active(
            serial.id, False
        )
        updated = service.update(
            asset.id,
            self.data(custom_fields={"mac": "AA:BB:CC:DD:EE:FF"}),
            expected_version=1,
        )
        self.assertEqual(updated.custom_fields["serial"], "SN1")

    def test_unchanged_inactive_reference_is_kept(self):
        service = self.service()
        asset = service.create(self.data())
        LocationService(self.session, self.p(self.world.admin)).set_active(
            self.world.location.id, False
        )
        updated = service.update(
            asset.id, self.data(name="Still here"), expected_version=1
        )
        self.assertEqual(updated.location_id, self.world.location.id)

    def test_location_must_fit_the_assets_org(self):
        service = self.service()
        b_only = add_location(self.session, "B Lab", org=self.world.org_b)
        with self.assertRaises(ValidationError) as caught:
            service.create(self.data(location_id=b_only.id))
        self.assertIn("location_id", caught.exception.errors)
        asset = service.create(
            self.data(
                asset_tag="B-1", org_id=self.world.org_b.id, location_id=b_only.id
            )
        )
        with self.assertRaises(ValidationError):  # org moved, location left behind
            service.update(
                asset.id,
                self.data(asset_tag="B-1", location_id=b_only.id),
                expected_version=1,
            )

    def test_scoped_visibility_and_search(self):
        staff = self.service()
        mine = staff.create(self.data(asset_tag="A-1", owner_id=None))
        other = staff.create(
            self.data(
                asset_tag="B-1",
                org_id=self.world.org_b.id,
                owner_id=None,
                name="Monitor",
                custom_fields={"mac": "11:22:33:44:55:66", "serial": "XYZ-99"},
            )
        )
        owned_elsewhere = staff.create(
            self.data(
                asset_tag="B-2",
                org_id=self.world.org_b.id,
                owner_id=self.world.user_a.id,
            )
        )
        user_view = self.service(self.world.user_a)
        visible = {a.asset_tag for a in user_view.search(AssetFilters()).items}
        self.assertEqual(visible, {"A-1", "B-2"})
        with self.assertRaises(NotFoundError):
            user_view.get(other.id)
        self.assertEqual(user_view.get(mine.id), mine)
        self.assertEqual(user_view.get_by_tag("b-2"), owned_elsewhere)
        with self.assertRaises(NotFoundError):
            user_view.get_by_tag("B-1")
        with self.assertRaises(NotFoundError):
            user_view.get_by_tag("NOPE")
        self.assertEqual([a.asset_tag for a in user_view.owned_by_me()], ["B-2"])

        def tags(**filters):
            return [a.asset_tag for a in staff.search(AssetFilters(**filters)).items]

        self.assertEqual(tags(q="monitor"), ["B-1"])
        self.assertEqual(tags(q="xyz-99"), ["B-1"])
        self.assertEqual(tags(q="100%"), [])
        self.assertEqual(tags(org_id=self.world.org_b.id), ["B-1", "B-2"])
        self.assertEqual(tags(owner_id=self.world.user_a.id), ["B-2"])
        self.assertEqual(
            tags(status="deployed", location_id=self.world.location.id),
            ["A-1", "B-1", "B-2"],
        )

    def test_orgless_user_sees_only_owned(self):
        staff = self.service()
        staff.create(self.data(asset_tag="A-1", owner_id=None))
        principal = Principal(id=self.world.user_b.id, role=Role.USER, org_id=None)
        self.assertEqual(
            AssetService(self.session, principal).search(AssetFilters()).total, 0
        )

    def test_pagination(self):
        staff = AssetService(self.session, self.p(self.world.manager), page_size=2)
        for i in range(5):
            staff.create(self.data(asset_tag=f"P-{i}", owner_id=None))
        page = staff.search(AssetFilters(), page=3)
        self.assertEqual(
            (page.total, page.pages, [a.asset_tag for a in page.items]), (5, 3, ["P-4"])
        )

    def test_history_requires_visibility(self):
        asset = self.service().create(
            self.data(org_id=self.world.org_b.id, owner_id=None)
        )
        with self.assertRaises(NotFoundError):
            self.service(self.world.user_a).history(asset.id)
        self.assertEqual(self.service().history(asset.id), [])


class RequestServiceTests(ServiceTestCase):
    def setUp(self):
        super().setUp()
        self.asset_a = add_asset(
            self.session, "A-1", self.world.org_a, self.world.location
        )
        self.asset_b = add_asset(
            self.session, "B-1", self.world.org_b, self.world.location
        )

    def service(self, user):
        return RequestService(self.session, self.p(user))

    def submit(self, user=None, **overrides):
        values = {
            "request_type": "repair",
            "title": "Broken screen",
            "asset_id": self.asset_a.id,
        }
        values.update(overrides)
        return self.service(user or self.world.user_a).submit(RequestInput(**values))

    def test_transfer_location_must_fit_the_destination_org(self):
        b_only = add_location(self.session, "B Lab", org=self.world.org_b)
        with self.assertRaises(ValidationError) as caught:
            self.submit(request_type="transfer", target_location_id=b_only.id)
        self.assertIn("target_location_id", caught.exception.errors)
        moved = self.submit(
            request_type="transfer",
            target_org_id=self.world.org_b.id,
            target_location_id=b_only.id,
        )
        self.assertEqual(moved.target_location_id, b_only.id)
        shared = self.submit(
            request_type="transfer", target_location_id=self.world.location.id
        )
        self.assertEqual(shared.target_location_id, self.world.location.id)

    def test_full_lifecycle(self):
        request = self.submit()
        manager = self.service(self.world.manager)
        manager.assign(request.id, self.world.manager.id)
        manager.assign(request.id, self.world.manager.id)  # no-op
        manager.change_status(request.id, "in_progress")
        manager.comment(request.id, "Replacement panel ordered.")
        manager.change_status(request.id, "fulfilled")
        self.assertIsNotNone(request.resolved_at)
        self.assertEqual(
            self.events(),
            [
                "RequestSubmitted",
                "RequestAssigned",
                "RequestStatusChanged",
                "RequestCommented",
                "RequestStatusChanged",
            ],
        )
        with self.assertRaises(ValidationError):
            manager.assign(request.id, None)
        self.assertEqual(
            [c.body for c in self.service(self.world.user_a).comments(request.id)],
            ["Replacement panel ordered."],
        )

    def test_requester_can_cancel_open_request_only(self):
        request = self.submit()
        user = self.service(self.world.user_a)
        with self.assertRaises(ValidationError):
            user.change_status(request.id, "in_progress")
        user.change_status(request.id, "cancelled")
        with self.assertRaises(ValidationError):
            user.change_status(request.id, "open")
        with self.assertRaises(ValidationError):
            user.change_status(request.id, "bogus")

    def test_validation(self):
        with self.assertRaises(ValidationError) as ctx:
            self.submit(asset_id=self.asset_b.id)
        self.assertIn("asset_id", ctx.exception.errors)
        with self.assertRaises(ValidationError):
            self.submit(request_type="teleport")
        inactive_org = add_org(self.session, "Gone", "GONE", active=False)
        inactive_loc = add_location(self.session, "Gone", active=False)
        with self.assertRaises(ValidationError) as ctx:
            self.submit(
                request_type="transfer",
                target_org_id=inactive_org.id,
                target_location_id=inactive_loc.id,
                description="x" * 5001,
            )
        self.assertEqual(
            set(ctx.exception.errors),
            {"target_org_id", "target_location_id", "description"},
        )
        new = self.submit(request_type="new_asset", asset_id=None, title="Need a dock")
        self.assertEqual(new.status, "open")

    def test_assignee_must_be_active_staff(self):
        request = self.submit()
        manager = self.service(self.world.manager)
        with self.assertRaises(ValidationError):
            manager.assign(request.id, self.world.user_a.id)
        with self.assertRaises(PermissionDeniedError):
            self.service(self.world.user_a).assign(request.id, self.world.manager.id)

    def test_visibility_and_scopes(self):
        mine = self.submit()
        theirs = self.submit(self.world.user_b, asset_id=self.asset_b.id)
        user_a = self.service(self.world.user_a)
        with self.assertRaises(NotFoundError):
            user_a.get(theirs.id)
        # Users cannot widen their scope.
        self.assertEqual(
            [r.id for r in user_a.search(RequestFilters(scope=RequestScope.ALL)).items],
            [mine.id],
        )
        manager = self.service(self.world.manager)
        self.assertEqual(
            manager.search(RequestFilters(scope=RequestScope.ALL)).total, 2
        )
        self.assertEqual(
            manager.search(RequestFilters(scope=RequestScope.UNASSIGNED)).total, 2
        )
        manager.assign(mine.id, self.world.manager.id)
        self.assertEqual(
            manager.search(RequestFilters(scope=RequestScope.ASSIGNED)).total, 1
        )
        manager.change_status(theirs.id, "rejected")
        self.assertEqual(
            manager.search(
                RequestFilters(scope=RequestScope.ALL, open_only=True)
            ).total,
            1,
        )
        self.assertEqual(
            manager.search(
                RequestFilters(scope=RequestScope.ALL, status="rejected")
            ).total,
            1,
        )
        self.assertEqual(
            manager.queue_counts(),
            {"unassigned": 0, "assigned": 1, "all": 1, "in_progress": 0},
        )
        self.assertEqual(len(manager.for_asset(self.asset_a.id)), 1)
        self.assertEqual(
            len(self.service(self.world.user_b).for_asset(self.asset_a.id)), 0
        )
        with self.assertRaises(PermissionDeniedError):
            user_a.queue_counts()

    def test_comments(self):
        request = self.submit()
        user = self.service(self.world.user_a)
        with self.assertRaises(ValidationError):
            user.comment(request.id, "   ")
        with self.assertRaises(ValidationError):
            user.comment(request.id, "x" * 5001)
        with self.assertRaises(NotFoundError):
            self.service(self.world.user_b).comment(request.id, "hi")

    def test_transitions_for(self):
        request = self.submit()
        self.assertEqual(
            [s.value for s in self.service(self.world.user_a).transitions_for(request)],
            ["cancelled"],
        )
        self.assertEqual(
            [
                s.value
                for s in self.service(self.world.manager).transitions_for(request)
            ],
            ["in_progress", "rejected"],
        )


class AuditServiceTests(ServiceTestCase):
    def test_history_projection_and_labels(self):
        bus = InProcessEventBus()
        bus.subscribe(DomainEvent, AuditLogHandler(self.session_factory))
        asset = AssetService(self.session, self.p(self.world.manager)).create(
            AssetInput(
                "H-1",
                "",
                "in_stock",
                self.world.org_a.id,
                self.world.location.id,
                self.world.user_a.id,
            )
        )
        OutboxDispatcher(self.session_factory, bus).dispatch_pending()
        entries = entity_history(self.session, "asset", asset.id)
        self.assertEqual([e.event_type for e in entries], ["AssetCreated"])
        labels = reference_labels(self.session, entries)
        self.assertEqual(labels["org_id"], {self.world.org_a.id: "Org A"})
        self.assertEqual(labels["owner_id"], {self.world.user_a.id: "user1"})
        audit = AuditService(self.session, self.p(self.world.manager))
        self.assertEqual(audit.search().total, 1)
        self.assertEqual(audit.search(entity_type="org").total, 0)
        with self.assertRaises(PermissionDeniedError):
            AuditService(self.session, self.p(self.world.user_a)).search()


if __name__ == "__main__":
    unittest.main()
