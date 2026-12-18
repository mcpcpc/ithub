"""Tests for the Intune device details: Graph parsing, sync, on-demand reads, page."""

import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta

from sqlalchemy import select

from ithub.db.models import IntuneDevice, IntuneDeviceLookup, IntuneSyncRun
from ithub.domain.intune import graph_label, is_mobile, normalize_reported_mac
from ithub.integrations.graph import (
    DeviceHardware,
    GraphError,
    GraphNotFoundError,
    HttpResponse,
    SignIn,
    UserInfo,
    device_hardware_from,
    managed_device_from,
)
from ithub.services.intune import (
    HARDWARE_RETRY,
    HARDWARE_TTL,
    DeviceHardwareService,
    HardwareStatus,
    requests_since,
)
from ithub.web.device_details import (
    build_details,
    compliance,
    format_bytes,
    format_memory,
    relative_long,
)
from tests import test_intune as base
from tests.fixtures.support import add_asset, add_field

NOW = base.NOW
guid = base.guid


class ParsingTests(unittest.TestCase):
    def test_managed_device_reads_the_new_fields(self):
        record = managed_device_from(
            {
                "id": guid(3),
                "azureADDeviceId": guid(2),
                "userId": guid(7).upper(),
                "userDisplayName": "Priya Raman",
                "emailAddress": "priya@example.test",
                "wiFiMacAddress": "5cbaef04217a",
                "ethernetMacAddress": None,
                "totalStorageSpaceInBytes": "511101108224",
                "freeStorageSpaceInBytes": 335007449088,
                "isEncrypted": True,
                "jailBroken": "Unknown",
                "managementCertificateExpirationDate": "2027-09-14T10:00:00Z",
                "enrolledDateTime": "2025-03-11T08:00:00Z",
                "deviceEnrollmentType": "windowsAzureADJoin",
                "managedDeviceOwnerType": "company",
            }
        )
        self.assertEqual(record.primary_user_id, guid(7))
        self.assertEqual(record.primary_user_name, "Priya Raman")
        self.assertEqual(record.wifi_mac, "5cbaef04217a")
        self.assertEqual(record.ethernet_mac, "")
        self.assertEqual(record.storage_total_bytes, 511101108224)
        self.assertEqual(record.storage_free_bytes, 335007449088)
        self.assertIs(record.is_encrypted, True)
        self.assertIsNone(record.is_supervised)
        self.assertEqual(record.cert_expires_at, datetime(2027, 9, 14, 10, 0))
        self.assertEqual(record.enrolled_at, datetime(2025, 3, 11, 8, 0))
        self.assertEqual(record.ownership, "company")

    def test_device_hardware_reads_beta_fields(self):
        hardware = device_hardware_from(
            {
                "physicalMemoryInBytes": 0,
                "processorArchitecture": "x64",
                "joinType": "azureADJoined",
                "hardwareInformation": {
                    "ipAddressV4": "10.42.16.83",
                    "wiredIPv4Addresses": ["10.1.1.5", "", 7],
                    "tpmVersion": "2.0",
                    "batteryHealthPercentage": 250,
                },
                "usersLoggedOn": [
                    {"userId": guid(8), "lastLogOnDateTime": "2026-11-01T00:00:00Z"},
                    {"userId": "not-a-guid"},
                    {"userId": guid(9), "lastLogOnDateTime": "2026-11-30T00:00:00Z"},
                ],
            }
        )
        self.assertIsNone(hardware.memory_bytes)  # 0 means unknown
        self.assertEqual(hardware.ip_address, "10.42.16.83")
        self.assertEqual(hardware.wired_ip_addresses, ("10.1.1.5",))
        self.assertIsNone(hardware.battery_health_percent)
        self.assertEqual([s.user_id for s in hardware.sign_ins], [guid(9), guid(8)])

    def test_garbage_hardware_is_empty(self):
        self.assertEqual(device_hardware_from({"hardwareInformation": []}).subnet, "")


class GraphClientTests(unittest.TestCase):
    def client(self, *responses):
        self.transport = base.ScriptedTransport(*responses)
        return base.HttpGraphClient(
            "tenant", "client", "s3cret", transport=self.transport,
            sleep=lambda _: None, clock=lambda: 0.0,
        )  # fmt: skip

    def test_device_hardware_uses_the_beta_endpoint(self):
        client = self.client(base.ok({"processorArchitecture": "arM64"}))
        hardware = client.device_hardware(guid(3))
        self.assertEqual(hardware.processor_architecture, "arM64")
        url = self.transport.sent[0].url
        self.assertTrue(
            url.startswith(
                f"https://graph.microsoft.com/beta/deviceManagement/managedDevices/"
                f"{guid(3)}?"
            )
        )
        self.assertIn("hardwareInformation", url)
        self.assertEqual(client.requests, 1)

    def test_users_skips_the_ones_graph_refuses(self):
        responses = {
            "responses": [
                {"id": "1", "status": 200,
                 "body": {"id": guid(8), "displayName": "Jordan Lee",
                          "userPrincipalName": "jordan@example.test"}},
                {"id": "2", "status": 403, "body": {}},
            ]
        }  # fmt: skip
        client = self.client(base.ok(responses))
        found = client.users([guid(8), guid(9), guid(8), "junk"])
        self.assertEqual(
            found, {guid(8): UserInfo(guid(8), "Jordan Lee", "jordan@example.test")}
        )
        self.assertEqual(client.requests, 2)
        body = json.loads(self.transport.sent[0].body)
        self.assertEqual(len(body["requests"]), 2)

    def test_users_without_ids_makes_no_request(self):
        client = self.client()
        self.assertEqual(client.users([]), {})
        self.assertEqual(client.requests, 0)

    def test_a_rejected_device_lookup_fails_the_sync(self):
        body = {"error": {"message": "Could not find a property named 'x'."}}
        client = self.client(
            base.ok({"responses": [{"id": "1", "status": 400, "body": body}]})
        )
        with self.assertRaises(GraphError) as caught:
            client.managed_devices([guid(2)])
        self.assertIn("Could not find a property", str(caught.exception))

    def test_device_hardware_not_found(self):
        client = self.client(HttpResponse(404, {}, b""))
        with self.assertRaises(GraphNotFoundError):
            client.device_hardware(guid(3))


class DomainTests(unittest.TestCase):
    def test_graph_label(self):
        self.assertEqual(graph_label({"company": "Corporate"}, "company"), "Corporate")
        self.assertEqual(graph_label({}, "someNewValue"), "Some new value")
        self.assertEqual(graph_label({}, "unknown"), "")
        self.assertEqual(graph_label({}, ""), "")

    def test_is_mobile(self):
        self.assertTrue(is_mobile("iOS"))
        self.assertTrue(is_mobile("AndroidEnterprise"))
        self.assertFalse(is_mobile("Windows"))
        self.assertFalse(is_mobile(""))

    def test_normalize_reported_mac(self):
        self.assertEqual(normalize_reported_mac("5cbaef04217a"), "5C:BA:EF:04:21:7A")
        self.assertEqual(normalize_reported_mac("not a mac"), "")

    def test_formatting(self):
        self.assertEqual(format_bytes(511_101_108_224), "511 GB")
        self.assertEqual(format_bytes(2_000_000_000_000), "2.0 TB")
        self.assertEqual(format_bytes(None), "")
        self.assertEqual(format_memory(34_359_738_368), "32 GB")
        self.assertEqual(relative_long(NOW + timedelta(days=270), NOW), "in 9 months")
        self.assertEqual(
            relative_long(NOW - timedelta(days=640), NOW), "1 year, 9 months ago"
        )
        self.assertEqual(relative_long(NOW - timedelta(days=3), NOW), "3 days ago")
        self.assertEqual(relative_long(NOW, NOW), "today")


# Sync and on-demand reads -------------------------------------------------------


def enrich(graph: base.FakeGraph, n: int, **changes) -> None:
    """Give device ``n``'s Intune record more details."""
    device_id = guid(2000 + n)
    graph.managed[device_id] = replace(graph.managed[device_id], **changes)


class SyncDetailsTests(base.IntuneTestCase):
    def test_sync_stores_the_details(self):
        self.graph.add_device(guid(900), 1, serial="SN1")
        enrich(
            self.graph, 1, wifi_mac="5cbaef04217a", ethernet_mac="bogus",
            storage_total_bytes=500, storage_free_bytes=100, is_encrypted=False,
            enrollment_type="windowsAzureADJoin", primary_user_id=guid(7),
        )  # fmt: skip
        self.run_sync()
        device = self.device(1)
        self.assertEqual(device.wifi_mac, "5C:BA:EF:04:21:7A")
        self.assertEqual(device.ethernet_mac, "")
        self.assertEqual(
            (device.storage_total_bytes, device.storage_free_bytes), (500, 100)
        )
        self.assertIs(device.is_encrypted, False)
        self.assertEqual(device.enrollment_type, "windowsAzureADJoin")
        self.assertEqual(device.primary_user_id, guid(7))


class HardwareServiceTests(base.IntuneTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.graph.add_device(guid(900), 1, serial="SN1")
        self.run_sync()
        self.graph.hardware[guid(3001)] = DeviceHardware(
            memory_bytes=2**35,
            tpm_version="2.0",
            sign_ins=(SignIn(guid(8), NOW - timedelta(hours=2)),),
        )
        self.graph.user_names[guid(8)] = UserInfo(guid(8), "Jordan Lee", "jl@x.test")

    def service(self, budget: int = 500) -> DeviceHardwareService:
        return DeviceHardwareService(
            self.session,
            self.world.principal(self.world.manager),
            lambda: self.graph,
            budget=budget,
            now=lambda: self.clock[0],
        )

    def test_reads_once_then_reuses_for_an_hour(self):
        device = self.device(1)
        self.assertTrue(self.service().status(device).due)
        status = self.service().refresh(device.id)
        self.assertFalse(status.due)
        self.assertEqual(status.data["memory_bytes"], 2**35)
        self.assertEqual(status.data["sign_ins"][0]["name"], "Jordan Lee")
        lookup = self.session.scalar(select(IntuneDeviceLookup))
        self.assertEqual(
            (lookup.requests, lookup.error, lookup.actor_id),
            (2, None, self.world.manager.id),
        )
        self.service().refresh(device.id)
        self.assertEqual(self.graph.hardware_calls, [guid(3001)])
        self.clock[0] += HARDWARE_TTL + timedelta(minutes=1)
        self.service().refresh(device.id)
        self.assertEqual(len(self.graph.hardware_calls), 2)

    def test_lookups_count_against_the_budget(self):
        device = self.device(1)
        synced = requests_since(self.session, NOW - timedelta(days=1))
        self.service().refresh(device.id)
        after = requests_since(self.session, NOW - timedelta(days=1))
        self.assertEqual(after - synced, 2)

    def test_over_budget_doesnt_call_graph(self):
        self.session.add(IntuneSyncRun(trigger="cli", started_at=NOW, requests=600))
        self.session.commit()
        status = self.service().refresh(self.device(1).id)
        self.assertTrue(status.over_budget)
        self.assertEqual(self.graph.hardware_calls, [])

    def test_failure_keeps_old_data_and_retries_soon(self):
        device = self.device(1)
        self.service().refresh(device.id)
        self.clock[0] += HARDWARE_TTL + timedelta(minutes=1)
        self.graph.hardware_fail = GraphError("Graph answered 500.", 500)
        status = self.service().refresh(device.id)
        self.assertEqual(status.error, "Graph answered 500.")
        self.assertEqual(status.data["tpm_version"], "2.0")
        self.assertFalse(status.due)
        self.clock[0] += HARDWARE_RETRY + timedelta(seconds=1)
        self.assertTrue(self.service().status(self.device(1)).due)
        self.graph.hardware_fail = None
        status = self.service().refresh(device.id)
        self.assertEqual(status.error, "")

    def test_device_gone_from_intune(self):
        self.graph.hardware_fail = GraphNotFoundError("gone", 404)
        status = self.service().refresh(self.device(1).id)
        self.assertEqual(status.error, "Intune no longer has this device.")
        self.assertIsNone(status.data)

    def test_unenrolled_or_unconfigured_is_never_read(self):
        device = self.device(1)
        device.managed_device_id = ""
        self.session.commit()
        status = self.service().refresh(device.id)
        self.assertTrue(status.unavailable)
        unconfigured = DeviceHardwareService(
            self.session, self.world.principal(self.world.manager), None, budget=500
        )
        device.managed_device_id = guid(3001)
        self.assertTrue(unconfigured.status(device).unavailable)
        self.assertEqual(self.graph.hardware_calls, [])

    def test_users_cannot_read(self):
        service = DeviceHardwareService(
            self.session, self.world.principal(self.world.user_a),
            lambda: self.graph, budget=500,
        )  # fmt: skip
        with self.assertRaises(base.PermissionDeniedError):
            service.refresh(self.device(1).id)


# Presentation ----------------------------------------------------------------


class BuildDetailsTests(unittest.TestCase):
    def device(self, **values) -> IntuneDevice:
        defaults = dict(
            entra_object_id=guid(1), entra_device_id=guid(2),
            managed_device_id=guid(3), operating_system="Windows",
            details_checked_at=NOW, primary_user="", primary_user_email="",
            primary_user_name="", primary_user_id="", wifi_mac="", ethernet_mac="",
            imei="", meid="", phone_number="", carrier="", jailbroken="",
            threat_state="", enrollment_type="", ownership="", management_agent="",
            category="", compliance_state="", manufacturer="", model="",
        )  # fmt: skip
        defaults.update(values)
        return IntuneDevice(**defaults)

    def rows(self, details, panel):
        return {row.label: row for row in details.panels[panel].rows}

    def test_windows_shows_desktop_rows_and_loading_placeholders(self):
        details = build_details(
            self.device(), asset=None, hardware=HardwareStatus(due=True),
            mac_fields={}, users_by_name={}, now=NOW,
        )  # fmt: skip
        hardware = self.rows(details, "hardware")
        self.assertEqual(hardware["Memory"].state, "loading")
        self.assertEqual(hardware["Storage"].state, "missing")
        self.assertNotIn("IMEI", self.rows(details, "network"))
        self.assertNotIn("Jailbroken", self.rows(details, "security"))
        self.assertTrue(details.show_sign_ins)

    def test_phone_shows_mobile_rows_only(self):
        details = build_details(
            self.device(operating_system="iOS", imei="352099001761481",
                        jailbroken="True"),
            asset=None, hardware=HardwareStatus(), mac_fields={},
            users_by_name={}, now=NOW,
        )  # fmt: skip
        self.assertEqual(self.rows(details, "network")["IMEI"].value, "352099001761481")
        self.assertNotIn("Memory", self.rows(details, "hardware"))
        self.assertEqual(self.rows(details, "security")["Jailbroken"].tone, "red")
        self.assertFalse(details.show_sign_ins)

    def test_unassigned_category_is_hidden(self):
        details = build_details(
            self.device(category="Unknown"), asset=None, hardware=HardwareStatus(),
            mac_fields={}, users_by_name={}, now=NOW,
        )  # fmt: skip
        self.assertNotIn("Device category", self.rows(details, "enrollment"))

    def test_not_yet_reported_device_hides_intune_rows(self):
        details = build_details(
            self.device(details_checked_at=None, managed_device_id=""),
            asset=None, hardware=HardwareStatus(unavailable=True),
            mac_fields={}, users_by_name={}, now=NOW,
        )  # fmt: skip
        self.assertFalse(details.reported)
        self.assertNotIn("Storage", self.rows(details, "hardware"))


class ComplianceTests(unittest.TestCase):
    def label(self, is_compliant, state):
        device = IntuneDevice(is_compliant=is_compliant, compliance_state=state)
        return compliance(device)

    def test_the_per_sync_flag_wins_over_a_stale_state(self):
        # compliance_state is re-read weekly, is_compliant on every sync
        self.assertEqual(self.label(False, "compliant"), ("Not compliant", "red"))
        self.assertEqual(self.label(True, "noncompliant"), ("Compliant", "green"))
        self.assertEqual(self.label(True, "ingraceperiod"), ("Compliant", "green"))

    def test_the_state_adds_detail_when_it_agrees(self):
        self.assertEqual(
            self.label(False, "conflict"), ("Conflicting policies", "amber")
        )
        self.assertEqual(
            self.label(False, "InGracePeriod"), ("In grace period", "amber")
        )

    def test_the_state_is_the_fallback_without_a_flag(self):
        self.assertEqual(
            self.label(None, "configmanager")[0], "Managed by Configuration Manager"
        )
        self.assertEqual(self.label(None, ""), ("", ""))


class DevicePageTests(base.IntuneAppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.add_group()
        self.graph.add_device(base.guid(900), 1, serial="SN1")
        enrich(
            self.graph, 1, wifi_mac="5C-BA-EF-04-21-7A", is_encrypted=True,
            primary_user="someone.else@example.test", primary_user_name="Someone Else",
            primary_user_id=guid(7), enrolled_at=NOW - timedelta(days=400),
        )  # fmt: skip
        self.graph.hardware[guid(3001)] = DeviceHardware(
            memory_bytes=2**35,
            ip_address="10.42.16.83",
            sign_ins=(
                SignIn(guid(8), NOW - timedelta(hours=2)),
                SignIn(guid(7), NOW - timedelta(days=20)),
            ),
        )
        self.graph.user_names[guid(8)] = UserInfo(
            guid(8), "Test user1", "user1@example.test"
        )
        self.synced()
        add_field(self.session, "mac", "mac_address", label="MAC address")
        self.asset = add_asset(
            self.session, "SN1", self.world.org_a, self.world.location,
            owner=self.world.user_a, custom={"mac": "5C:BA:EF:04:21:7A"},
        )  # fmt: skip
        self.synced()  # links the asset by serial
        self.url = f"/fleet/devices/{self.device(1).id}"
        self.page_url = f"/assets/{self.asset.id}?tab=intune"

    def test_linked_device_page_redirects_to_the_asset(self):
        response = self.browser("tech1").get(self.url)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], self.page_url)

    def test_page_shows_synced_details_and_loads_the_rest(self):
        page = self.browser("tech1").get(self.page_url).text
        self.assertIn("5C:BA:EF:04:21:7A", page)
        self.assertIn("Matches the asset&#39;s MAC address", page)
        self.assertIn("Encrypted", page)
        self.assertIn(f'hx-get="{self.url}/details"', page)
        self.assertIn("Loading…", page)
        self.assertIn("Intune's primary user isn't the asset's owner", page)
        self.assertEqual(self.graph.hardware_calls, [])  # the page itself never calls

    def test_overview_summarizes_the_synced_details(self):
        page = self.browser("tech1").get(f"/assets/{self.asset.id}").text
        self.assertIn('id="intune-heading"', page)
        self.assertIn("Encrypted", page)
        self.assertIn("Not the asset's owner", page)  # Intune's primary user
        self.assertEqual(page.count(">Compliant<"), 1)  # only the header chip
        intune_tab = self.browser("tech1").get(self.page_url).text
        self.assertNotIn("<dt>Compliance</dt><dd>Compliant", intune_tab)
        self.assertIn('href="?tab=intune"', page)
        self.assertNotIn("hx-get", page)  # the overview never spends Graph budget
        self.assertNotIn("Loading…", page)

    def test_unknown_tab_shows_the_overview(self):
        page = self.browser("tech1").get(f"/assets/{self.asset.id}?tab=nope").text
        self.assertIn('id="intune-heading"', page)

    def test_owner_sees_no_intune_tab(self):
        browser = self.browser("user1")
        page = browser.get(f"/assets/{self.asset.id}").text
        self.assertNotIn("?tab=intune", page)
        self.assertNotIn('id="intune-heading"', page)
        page = browser.get(self.page_url).text  # falls back to the overview
        self.assertNotIn("Intune details", page)
        self.assertNotIn("5C:BA:EF:04:21:7A", page.split("Metadata")[0])

    def test_details_partial_reads_graph_once(self):
        browser = self.browser("tech1")
        partial = browser.get(self.url + "/details").text
        self.assertNotIn("<html", partial)
        self.assertNotIn("hx-get", partial)
        self.assertIn("32 GB", partial)
        self.assertIn("10.42.16.83", partial)
        self.assertIn("Asset owner", partial)  # user1 signed in and owns the asset
        self.assertIn("Someone Else", partial)  # primary user, named from the sync
        page = browser.get(self.page_url).text
        self.assertIn("32 GB", page)
        self.assertNotIn(f'hx-get="{self.url}/details"', page)
        self.assertEqual(self.graph.hardware_calls, [guid(3001)])

    def test_users_cannot_load_details(self):
        response = self.browser("user1").get(self.url + "/details")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.graph.hardware_calls, [])

    def test_device_without_intune_record(self):
        self.graph.add_device(base.guid(900), 2)
        self.synced()
        page = self.browser("tech1").get(f"/fleet/devices/{self.device(2).id}").text
        self.assertIn("Not enrolled in Intune", page)
        self.assertNotIn('hx-trigger="load"', page)


class MigrationRoundTripTests(unittest.TestCase):
    def test_downgrade_and_upgrade_again(self):
        import tempfile
        from pathlib import Path

        from alembic import command
        from alembic.config import Config

        from tests.test_runtime import ALEMBIC_INI

        with tempfile.TemporaryDirectory() as directory:
            url = f"sqlite:///{Path(directory) / 'test.db'}"
            config = Config(ALEMBIC_INI)
            config.set_main_option("sqlalchemy.url", url)
            config.attributes["configure_logger"] = False
            command.upgrade(config, "head")
            command.downgrade(config, "0001")
            command.upgrade(config, "head")


if __name__ == "__main__":
    unittest.main()
