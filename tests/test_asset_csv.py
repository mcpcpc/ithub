"""Tests for bulk asset CSV import and export (service and web)."""

import csv
import io
import unittest
from unittest import mock

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ithub.db.models import Asset, OutboxEvent
from ithub.domain.roles import Role
from ithub.services.asset_csv import (
    CORE_COLUMNS,
    FILE_ERROR_LINE,
    INTUNE_COLUMNS,
    AssetCsvService,
    from_cell,
    to_cell,
)
from ithub.services.assets import AssetFilters, AssetInput, AssetService
from ithub.services.common import PermissionDeniedError
from tests.fixtures.support import (
    AppTestCase,
    DbTestCase,
    add_asset,
    add_field,
    add_location,
    add_user,
)

HEADER = "asset_tag,name,status,org,location,owner"


def _csv(*lines: str) -> bytes:
    """Join CSV lines into the bytes of an uploaded file."""
    return ("\r\n".join(lines) + "\r\n").encode()


def _rows(text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(text)))


class CellTests(unittest.TestCase):
    def test_formula_guard_round_trips(self):
        for text in ("=SUM(A1)", "+1", "-x", "@cmd", "\tx", "\rx"):
            with self.subTest(text=text):
                self.assertEqual(to_cell(text), f"'{text}")
                self.assertEqual(from_cell(to_cell(text)), text)

    def test_plain_values(self):
        self.assertEqual(to_cell("Laptop"), "Laptop")
        self.assertEqual(to_cell(None), "")
        self.assertEqual(to_cell(True), "yes")
        self.assertEqual(to_cell(False), "no")
        self.assertEqual(to_cell(-5), -5)
        self.assertEqual(to_cell(2.5), 2.5)
        self.assertEqual(from_cell("'quoted"), "'quoted")
        self.assertEqual(from_cell("'"), "'")


class CsvServiceTestCase(DbTestCase):
    def setUp(self):
        super().setUp()
        w = self.world
        self.org_a_room = add_location(self.session, "A Room", org=w.org_a)
        self.org_b_room = add_location(self.session, "B Room", org=w.org_b)
        self.serial = add_field(self.session, "serial", sort_order=1)
        self.mac = add_field(self.session, "mac", "mac_address", sort_order=2)
        self.leased = add_field(self.session, "leased", "boolean", sort_order=3)
        self.ram = add_field(self.session, "ram_gb", "number", sort_order=4)
        add_field(self.session, "old_code", active=False)

    def service(self, user=None) -> AssetCsvService:
        principal = self.world.principal(user or self.world.manager)
        return AssetCsvService(self.session, principal)

    def asset(self, tag: str) -> Asset:
        self.session.expire_all()
        return self.session.scalar(select(Asset).where(Asset.asset_tag == tag))

    def events(self) -> int:
        return self.session.scalar(select(func.count(OutboxEvent.id)))


class ExportTests(CsvServiceTestCase):
    def test_exports_core_columns_and_active_fields(self):
        w = self.world
        add_asset(
            self.session,
            "LAP-1",
            w.org_a,
            self.org_a_room,
            owner=w.user_a,
            name="=HYPERLINK()",
            custom={"serial": "SN1", "leased": True, "ram_gb": 16, "old_code": "x"},
        )
        add_asset(self.session, "LAP-2", w.org_b, w.location, status="in_stock")
        rows = _rows(self.service().export(AssetFilters()))
        header = list(rows[0])
        self.assertEqual(
            header,
            [*CORE_COLUMNS, *INTUNE_COLUMNS, "serial", "mac", "leased", "ram_gb"],
        )
        self.assertEqual(
            rows[0],
            {
                "asset_tag": "LAP-1",
                "name": "'=HYPERLINK()",
                "status": "deployed",
                "org": "ORGA",
                "location": "A Room",
                "owner": "user1",
                "version": "1",
                "intune": "expected",
                "intune_reason": "",
                "serial": "SN1",
                "mac": "",
                "leased": "yes",
                "ram_gb": "16",
            },
        )
        self.assertEqual(
            (rows[1]["asset_tag"], rows[1]["owner"], rows[1]["status"]),
            ("LAP-2", "", "in_stock"),
        )

    def test_export_follows_filters(self):
        w = self.world
        add_asset(self.session, "LAP-1", w.org_a, w.location)
        add_asset(self.session, "LAP-2", w.org_b, w.location)
        rows = _rows(self.service().export(AssetFilters(org_id=w.org_b.id)))
        self.assertEqual([r["asset_tag"] for r in rows], ["LAP-2"])

    def test_users_cannot_export(self):
        with self.assertRaises(PermissionDeniedError):
            self.service(self.world.user_a).export(AssetFilters())


class ImportTests(CsvServiceTestCase):
    def test_creates_assets(self):
        content = _csv(
            f"{HEADER},serial,mac,leased",
            "lap-1,Latitude,In stock,orga,A Room,USER1,SN1,3c22fb01070d,yes",
            "LAP-2,,deployed,Org B,HQ Room 101,,,,",
        )
        result = self.service().import_csv(content)
        self.assertEqual(result.problems, [])
        self.assertEqual((result.created, result.updated, result.applied), (2, 0, True))
        first = self.asset("LAP-1")
        self.assertEqual(
            (first.name, first.status, first.org_id, first.location_id),
            ("Latitude", "in_stock", self.world.org_a.id, self.org_a_room.id),
        )
        self.assertEqual(first.owner_id, self.world.user_a.id)
        self.assertEqual(
            first.custom_fields,
            {"serial": "SN1", "mac": "3C:22:FB:01:07:0D", "leased": True},
        )
        self.assertEqual(self.asset("LAP-2").location_id, self.world.location.id)
        self.assertEqual(self.events(), 2)

    def test_export_imports_back_unchanged(self):
        w = self.world
        add_asset(
            self.session,
            "LAP-1",
            w.org_a,
            self.org_a_room,
            owner=w.user_a,
            name="-dash",
            custom={"serial": "SN1", "leased": False, "ram_gb": 2.5, "old_code": "x"},
        )
        exported = self.service().export(AssetFilters()).encode("utf-8-sig")
        result = self.service().import_csv(exported)
        self.assertEqual(result.problems, [])
        self.assertEqual((result.created, result.updated, result.unchanged), (0, 0, 1))
        asset = self.asset("LAP-1")
        self.assertEqual((asset.version, asset.name), (1, "-dash"))
        self.assertEqual(asset.custom_fields["old_code"], "x")
        self.assertEqual(self.events(), 0)

    def test_absent_yes_no_columns_leave_the_asset_unchanged(self):
        add_asset(self.session, "LAP-2", self.world.org_a, self.org_a_room)
        result = self.service().import_csv(_csv("asset_tag,name", "LAP-2,Laptop"))
        self.assertEqual((result.updated, result.unchanged), (0, 1))
        asset = self.asset("LAP-2")
        self.assertEqual((asset.version, asset.custom_fields), (1, {}))
        self.assertEqual(self.events(), 0)
        # A present column still sets it, and an empty cell still means "no".
        self.service().import_csv(_csv("asset_tag,leased", "LAP-2,yes"))
        self.assertIs(self.asset("LAP-2").custom_fields["leased"], True)
        self.service().import_csv(_csv("asset_tag,leased", "LAP-2,"))
        self.assertIs(self.asset("LAP-2").custom_fields["leased"], False)

    def test_new_assets_still_default_yes_no_fields_to_no(self):
        self.service().import_csv(
            _csv(f"{HEADER}", "LAP-9,Laptop,in_stock,ORGA,A Room,")
        )
        self.assertIs(self.asset("LAP-9").custom_fields["leased"], False)

    def test_intune_columns_update_the_flag(self):
        add_asset(self.session, "LAP-1", self.world.org_a, self.org_a_room)
        add_asset(self.session, "LAP-2", self.world.org_a, self.org_a_room)
        result = self.service().import_csv(
            _csv(
                "asset_tag,intune,intune_reason",
                "LAP-1,not_managed,",
                "LAP-2,maybe,",
            )
        )
        self.assertFalse(result.applied)
        self.assertEqual(
            sorted(p.column for p in result.problems), ["intune", "intune_reason"]
        )
        result = self.service().import_csv(
            _csv(
                "asset_tag,intune,intune_reason",
                "LAP-1,Not managed,engineering",
                "LAP-2,,",
            )
        )
        self.assertTrue(result.applied)
        asset = self.asset("LAP-1")
        self.assertEqual(
            (asset.intune_managed, asset.intune_exempt_reason), (False, "engineering")
        )
        self.assertTrue(self.asset("LAP-2").intune_managed)
        result = self.service().import_csv(
            _csv("asset_tag,intune,intune_reason", "LAP-1,expected,")
        )
        self.assertTrue(result.applied)
        self.assertTrue(self.asset("LAP-1").intune_managed)

    def test_update_keeps_missing_columns_and_clears_empty_cells(self):
        w = self.world
        add_asset(
            self.session,
            "LAP-1",
            w.org_a,
            self.org_a_room,
            owner=w.user_a,
            custom={"serial": "SN1", "mac": "3C:22:FB:01:07:0D", "leased": True},
        )
        result = self.service().import_csv(
            _csv("asset_tag,status,serial", "LAP-1,in_repair,")
        )
        self.assertEqual((result.updated, result.applied), (1, True))
        asset = self.asset("LAP-1")
        self.assertEqual((asset.status, asset.owner_id), ("in_repair", w.user_a.id))
        self.assertEqual(
            asset.custom_fields, {"mac": "3C:22:FB:01:07:0D", "leased": True}
        )
        self.assertEqual(asset.version, 2)
        event = self.session.scalar(select(OutboxEvent))
        self.assertEqual(event.event_type, "AssetUpdated")
        self.assertEqual(set(event.payload["changes"]), {"status", "custom.serial"})

    def test_one_bad_row_saves_nothing(self):
        content = _csv(
            HEADER,
            "LAP-1,,deployed,ORGA,A Room,",
            "LAP-2,,broken,NOPE,A Room,ghost",
            "LAP-3,,deployed,ORGB,A Room,",
        )
        result = self.service().import_csv(content)
        self.assertFalse(result.applied)
        self.assertEqual(
            [(p.line, p.column) for p in result.problems],
            [(3, "status"), (3, "org"), (3, "owner"), (4, "location")],
        )
        self.assertIsNone(self.asset("LAP-1"))
        self.assertEqual(self.events(), 0)

    def test_service_validation_errors_name_the_column(self):
        content = _csv("asset_tag,status,org,location,mac", "LAP-1,,,,nope")
        result = self.service().import_csv(content)
        self.assertEqual(
            {p.column for p in result.problems},
            {"status", "org", "location", "mac"},
        )

    def test_check_only_counts_without_saving(self):
        w = self.world
        add_asset(self.session, "LAP-1", w.org_a, w.location)
        content = _csv(
            "asset_tag,name,status,org,location",
            "LAP-1,Renamed,deployed,ORGA,HQ Room 101",
            "LAP-2,New,in_stock,ORGA,HQ Room 101",
        )
        result = self.service().import_csv(content, dry_run=True)
        self.assertEqual(
            (result.created, result.updated, result.applied), (1, 1, False)
        )
        self.assertIsNone(self.asset("LAP-2"))
        self.assertEqual(self.asset("LAP-1").name, "Laptop")
        self.assertEqual(self.events(), 0)

    def test_header_problems(self):
        cases = {
            b"": "empty",
            b"name,status\r\n": "asset_tag",
            b"asset_tag,colour\r\n": "no column",
            b"asset_tag,old_code\r\n": "retired",
            b"asset_tag,Name,name\r\n": "more than once",
            b"asset_tag,,name\r\n": "no name",
            "asset_tag\r\nCAFÉ\r\n".encode("latin-1"): "UTF-8",
        }
        for content, message in cases.items():
            with self.subTest(content=content):
                result = self.service().import_csv(content)
                self.assertFalse(result.applied)
                self.assertIn(message, " ".join(p.message for p in result.problems))

    def test_bom_and_semicolons(self):
        content = "asset_tag;status;org;location\r\nLAP-1;deployed;ORGA;A Room\r\n"
        result = self.service().import_csv(content.encode("utf-8-sig"))
        self.assertEqual((result.created, result.problems), (1, []))

    def test_row_problems(self):
        w = self.world
        add_asset(self.session, "LAP-9", w.org_a, w.location)
        content = _csv(
            "asset_tag,org,location,version",
            ",ORGA,A Room,",
            "LAP-9,ORGA,A Room,x",
            "LAP-9,ORGA,A Room,",
            "LAP-8,ORGA",
            ",,,",
        )
        result = self.service().import_csv(content)
        self.assertEqual(
            [(p.line, p.column) for p in result.problems],
            [(2, "asset_tag"), (3, "version"), (4, "asset_tag"), (5, "")],
        )

    def test_location_name_shared_by_two_orgs_needs_the_org(self):
        add_location(self.session, "Store", org=self.world.org_a)
        add_location(self.session, "Store", org=self.world.org_b)
        result = self.service().import_csv(
            _csv("asset_tag,status,location", "LAP-1,deployed,store")
        )
        self.assertIn(
            "Set the org column", " ".join(p.message for p in result.problems)
        )

    def test_changed_since_export_is_refused(self):
        w = self.world
        asset = add_asset(self.session, "LAP-1", w.org_a, w.location)
        exported = self.service().export(AssetFilters()).encode()
        theirs = AssetInput(
            asset_tag="LAP-1",
            name="Theirs",
            status=asset.status,
            org_id=asset.org_id,
            location_id=asset.location_id,
        )
        AssetService(self.session, w.principal(w.admin)).update(
            asset.id, theirs, expected_version=1
        )
        mine = exported.replace(b",Laptop,", b",Mine,")
        result = self.service().import_csv(mine)
        self.assertEqual([p.column for p in result.problems], ["version"])
        self.assertIn("now version 2", result.problems[0].message)
        self.assertEqual(self.asset("LAP-1").name, "Theirs")

    def test_concurrent_tag_collision_saves_nothing(self):
        content = _csv(HEADER, "LAP-1,,deployed,ORGA,A Room,")
        with mock.patch.object(
            self.session,
            "flush",
            side_effect=IntegrityError("insert", {}, Exception("unique")),
        ):
            result = self.service().import_csv(content)
        self.assertFalse(result.applied)
        self.assertEqual(result.created, 0)
        self.assertEqual(result.problems[0].line, FILE_ERROR_LINE)
        self.assertIn("try again", result.problems[0].message)

    def test_malformed_csv(self):
        huge = "x" * (csv.field_size_limit() + 1)
        result = self.service().import_csv(_csv("asset_tag,name", f"LAP-1,{huge}"))
        self.assertIn("not valid CSV", result.problems[0].message)

    def test_users_cannot_import(self):
        with self.assertRaises(PermissionDeniedError):
            self.service(self.world.user_a).import_csv(_csv("asset_tag", "LAP-1"))

    def test_inactive_owner_is_refused(self):
        add_user(self.session, "gone", Role.USER, active=False)
        result = self.service().import_csv(
            _csv(HEADER, "LAP-1,,deployed,ORGA,A Room,gone")
        )
        self.assertEqual([p.column for p in result.problems], ["owner"])


class CsvWebTests(AppTestCase):
    def setUp(self):
        super().setUp()
        w = self.world
        add_asset(self.session, "LAP-1", w.org_a, w.location)
        add_asset(self.session, "LAP-2", w.org_b, w.location)

    def upload(self, browser, content: bytes, mode: str = "import"):
        browser.get("/assets/import")
        return browser.post(
            "/assets/import",
            {"mode": mode},
            files={"file": ("assets.csv", content, "text/csv")},
        )

    def test_users_are_denied(self):
        browser = self.browser("user1")
        self.assertEqual(browser.get("/assets/export.csv").status_code, 403)
        self.assertEqual(browser.get("/assets/import").status_code, 403)
        response = browser.post(
            "/assets/import",
            files={"file": ("a.csv", _csv("asset_tag", "LAP-9"), "text/csv")},
        )
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("/assets/import", browser.get("/assets").text)
        self.assertNotIn("/assets/export.csv", browser.get("/assets").text)

    def test_export_download(self):
        for username in ("tech1", "admin1"):
            with self.subTest(username=username):
                browser = self.browser(username)
                self.assertIn("/assets/export.csv", browser.get("/assets").text)
                response = browser.get(
                    f"/assets/export.csv?org_id={self.world.org_b.id}"
                )
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.headers["content-type"].startswith("text/csv"))
                self.assertIn("attachment", response.headers["content-disposition"])
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertTrue(response.content.startswith(b"\xef\xbb\xbf"))
                rows = _rows(response.content.decode("utf-8-sig"))
                self.assertEqual([r["asset_tag"] for r in rows], ["LAP-2"])

    def test_import_page_lists_columns(self):
        add_field(self.session, "serial", label="Serial number")
        response = self.browser("tech1").get("/assets/import")
        self.assertEqual(response.status_code, 200)
        self.assertIn('<span class="tag">serial</span>', response.text)
        self.assertIn('enctype="multipart/form-data"', response.text)

    def test_import_requires_csrf(self):
        browser = self.browser("tech1")
        response = browser.post(
            "/assets/import",
            csrf=False,
            files={"file": ("a.csv", _csv("asset_tag", "LAP-9"), "text/csv")},
        )
        self.assertEqual(response.status_code, 403)

    def test_missing_file(self):
        browser = self.browser("tech1")
        browser.get("/assets/import")
        response = browser.post("/assets/import", {"mode": "import"})
        self.assertEqual(response.status_code, 422)
        self.assertIn("Choose a CSV file", response.text)

    def test_check_then_import(self):
        browser = self.browser("tech1")
        content = _csv(
            "asset_tag,status,org,location", "LAP-3,in_stock,ORGA,HQ Room 101"
        )
        response = self.upload(browser, content, mode="check")
        self.assertEqual(response.status_code, 200)
        self.assertIn("ready to import", response.text)
        self.assertIsNone(
            self.session.scalar(select(Asset).where(Asset.asset_tag == "LAP-3"))
        )
        response = self.upload(browser, content)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/assets")
        self.assertIn("1 created", browser.get("/assets").text)
        self.assertIsNotNone(
            self.session.scalar(select(Asset).where(Asset.asset_tag == "LAP-3"))
        )

    def test_problems_are_listed(self):
        browser = self.browser("admin1")
        response = self.upload(browser, _csv("asset_tag,status", "LAP-3,lost"))
        self.assertEqual(response.status_code, 422)
        self.assertIn("Nothing was imported", response.text)
        self.assertIn('<span class="tag">status</span>', response.text)
