"""Tests for the Intune integration: Graph client, sync, Fleet health and pages."""

import json
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from sqlalchemy import select

from ithub.config import Settings
from ithub.db.models import (
    Asset,
    AssetDeviceLink,
    Base,
    IntuneDevice,
    IntuneGroup,
    IntuneSyncRun,
    OutboxEvent,
)
from ithub.domain.intune import (
    DeviceHealth,
    device_health,
    normalize_object_id,
    normalize_serial,
)
from ithub.integrations.graph import (
    DeviceHardware,
    EntraDevice,
    GraphAuthError,
    GraphError,
    GraphNotFoundError,
    GroupInfo,
    HttpGraphClient,
    HttpRequest,
    HttpResponse,
    ManagedDevice,
    UserInfo,
    parse_graph_datetime,
    tls_context,
    urllib_transport,
)
from ithub.main import create_app, default_graph_client_factory
from ithub.services.common import PermissionDeniedError, ValidationError
from ithub.services.fleet import FleetService, FleetView, segments
from ithub.services.intune import (
    IntuneGroupService,
    IntuneLinkService,
    IntuneSync,
    SyncTrigger,
    refresh_available_at,
    scheduled_sync_if_due,
)
from tests.fixtures.support import (
    AppTestCase,
    Browser,
    DbTestCase,
    FakeHasher,
    RecordingNotifier,
    World,
    add_asset,
    make_settings,
)

NOW = datetime(2026, 12, 1, 12, 0)


def guid(n: int) -> str:
    """A made-up object ID; never a real tenant's."""
    return f"00000000-0000-4000-8000-{n:012d}"


class FakeGraph:
    """An in-memory stand-in for HttpGraphClient."""

    def __init__(self) -> None:
        self.groups: dict[str, tuple[str, list[EntraDevice]]] = {}
        self.managed: dict[str, ManagedDevice] = {}
        self.lookups: list[list[str]] = []
        self.fail: GraphError | None = None
        self.hardware: dict[str, DeviceHardware] = {}
        self.user_names: dict[str, UserInfo] = {}
        self.hardware_calls: list[str] = []
        self.hardware_fail: GraphError | None = None
        self.requests = 0
        self.waits = 0

    def add_group(self, object_id: str, name: str = "Laptops") -> None:
        self.groups[object_id] = (name, [])

    def add_device(
        self,
        group_id: str,
        n: int,
        *,
        serial: str = "",
        compliant: bool | None = True,
        signin: datetime | None = None,
        name: str = "",
    ) -> EntraDevice:
        device = EntraDevice(
            object_id=guid(1000 + n),
            device_id=guid(2000 + n),
            display_name=name or f"PC-{n:03d}",
            is_compliant=compliant,
            last_signin_at=signin or NOW - timedelta(days=1),
            model="Latitude 7450",
        )
        self.groups[group_id][1].append(device)
        if serial:
            self.managed[device.device_id] = ManagedDevice(
                managed_device_id=guid(3000 + n),
                entra_device_id=device.device_id,
                serial_number=serial,
                compliance_state="compliant" if compliant else "noncompliant",
                primary_user=f"user{n}@example.com",
            )
        return device

    def remove_device(self, group_id: str, n: int) -> None:
        name, devices = self.groups[group_id]
        self.groups[group_id] = (
            name,
            [d for d in devices if d.object_id != guid(1000 + n)],
        )

    def group(self, object_id: str) -> GroupInfo:
        self.requests += 2
        if object_id not in self.groups:
            raise GraphNotFoundError("Graph couldn't find that object.", 404)
        name, devices = self.groups[object_id]
        return GroupInfo(object_id, name, len(devices))

    def group_devices(self, object_id: str) -> list[EntraDevice]:
        self.requests += 1
        if self.fail is not None:
            raise self.fail
        return list(self.groups.get(object_id, ("", []))[1])

    def managed_devices(self, entra_device_ids):
        ids = list(entra_device_ids)
        self.lookups.append(ids)
        self.requests += -(-len(ids) // 20)
        return {i: self.managed[i] for i in ids if i in self.managed}

    def device_hardware(self, managed_device_id: str) -> DeviceHardware:
        self.hardware_calls.append(managed_device_id)
        self.requests += 1
        if self.hardware_fail is not None:
            raise self.hardware_fail
        return self.hardware.get(managed_device_id, DeviceHardware())

    def users(self, user_ids):
        ids = list(user_ids)
        self.requests += len(ids)
        return {i: self.user_names[i] for i in ids if i in self.user_names}


# Domain ----------------------------------------------------------------------


class DomainTests(unittest.TestCase):
    def test_normalize_serial_drops_placeholders(self):
        self.assertEqual(normalize_serial("  ab-12 c "), "AB12C")
        for junk in ("", None, "0000000", "To Be Filled By O.E.M.", "Default string"):
            with self.subTest(junk=junk):
                self.assertEqual(normalize_serial(junk), "")

    def test_normalize_object_id(self):
        self.assertEqual(normalize_object_id(f" {guid(1).upper()} "), guid(1))
        self.assertIsNone(normalize_object_id("not-a-guid"))

    def test_device_health(self):
        recent, old = NOW - timedelta(days=2), NOW - timedelta(days=45)
        cases = [
            (False, recent, DeviceHealth.NON_COMPLIANT),
            (False, old, DeviceHealth.NON_COMPLIANT),
            (True, old, DeviceHealth.STALE),
            (True, None, DeviceHealth.STALE),
            (True, recent, DeviceHealth.COMPLIANT),
        ]
        for compliant, signin, expected in cases:
            with self.subTest(compliant=compliant, signin=signin):
                self.assertEqual(
                    device_health(compliant, signin, now=NOW, stale_days=30), expected
                )

    def test_parse_graph_datetime(self):
        self.assertEqual(
            parse_graph_datetime("2026-11-30T08:15:02.1234567Z"),
            datetime(2026, 11, 30, 8, 15, 2, 123456),
        )
        self.assertIsNone(parse_graph_datetime("0001-01-01T00:00:00Z"))
        self.assertIsNone(parse_graph_datetime("garbage"))


# Graph client ------------------------------------------------------------------


class ScriptedTransport:
    """Answers token requests itself and Graph requests from a script."""

    def __init__(self, *responses: HttpResponse) -> None:
        self.responses = list(responses)
        self.sent: list[HttpRequest] = []
        self.tokens = 0

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if request.url.startswith("https://login.microsoftonline.com/"):
            self.tokens += 1
            body = {"access_token": f"token-{self.tokens}", "expires_in": 3600}
            return HttpResponse(200, {}, json.dumps(body).encode())
        self.sent.append(request)
        return self.responses.pop(0)


def ok(payload, headers=None) -> HttpResponse:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return HttpResponse(200, headers or {}, body)


class GraphClientTests(unittest.TestCase):
    def client(self, transport, **kwargs) -> HttpGraphClient:
        self.slept: list[float] = []
        return HttpGraphClient(
            "tenant", "client", "s3cret", transport=transport,
            sleep=self.slept.append, clock=lambda: 0.0, **kwargs,
        )  # fmt: skip

    def test_group_devices_follows_paging_and_reuses_the_token(self):
        page2 = "https://graph.microsoft.com/v1.0/next-page"
        transport = ScriptedTransport(
            ok({"value": [{"id": guid(1), "deviceId": guid(2)}],
                "@odata.nextLink": page2}),
            ok({"value": [{"id": guid(3), "deviceId": guid(4), "isCompliant": False},
                          {"id": guid(5)}]}),
        )  # fmt: skip
        client = self.client(transport)
        devices = client.group_devices(guid(9))
        self.assertEqual([d.object_id for d in devices], [guid(1), guid(3)])
        self.assertIs(devices[1].is_compliant, False)
        self.assertEqual((client.requests, transport.tokens), (2, 1))
        first = transport.sent[0]
        self.assertIn("%24select=", first.url)
        self.assertIn("%24top=999", first.url)
        self.assertEqual(first.headers["Authorization"], "Bearer token-1")
        self.assertEqual(first.headers["ConsistencyLevel"], "eventual")

    def test_throttling_waits_for_retry_after(self):
        transport = ScriptedTransport(
            HttpResponse(429, {"retry-after": "7"}, b""),
            ok({"value": []}),
        )
        client = self.client(transport)
        self.assertEqual(client.group_devices(guid(9)), [])
        self.assertEqual((self.slept, client.waits, client.requests), ([7.0], 1, 2))

    def test_gives_up_after_max_retries(self):
        transport = ScriptedTransport(*[HttpResponse(503, {}, b"") for _ in range(3)])
        client = self.client(transport, max_retries=2)
        with self.assertRaises(GraphError):
            client.group_devices(guid(9))
        self.assertEqual(len(self.slept), 2)

    def test_errors_map_to_exceptions_without_the_secret(self):
        cases = [
            (401, GraphAuthError),
            (403, GraphAuthError),
            (404, GraphNotFoundError),
        ]
        for status, error in cases:
            with self.subTest(status=status):
                client = self.client(ScriptedTransport(HttpResponse(status, {}, b"")))
                with self.assertRaises(error) as caught:
                    client.group(guid(9))
                self.assertNotIn("s3cret", str(caught.exception))

    def test_token_failure_is_an_auth_error(self):
        def transport(request):
            body = {"error": "invalid_client", "error_codes": [7000215]}
            return HttpResponse(401, {}, json.dumps(body).encode())

        with self.assertRaises(GraphAuthError) as caught:
            self.client(transport).group(guid(9))
        self.assertIn("AADSTS7000215", str(caught.exception))

    def test_group_reads_name_and_count(self):
        transport = ScriptedTransport(
            ok({"id": guid(9), "displayName": "Finance laptops"}),
            ok(b"\xef\xbb\xbf42"),
        )
        info = self.client(transport).group(guid(9).upper())
        self.assertEqual(info, GroupInfo(guid(9), "Finance laptops", 42))
        count_request = transport.sent[1]
        self.assertTrue(count_request.url.endswith("/$count"))
        # Graph answers $count in text/plain and refuses (415) an Accept of JSON.
        self.assertEqual(count_request.headers["Accept"], "text/plain")
        self.assertEqual(count_request.headers["ConsistencyLevel"], "eventual")

    def test_group_without_a_count_is_still_found(self):
        unsupported = json.dumps({"error": {"message": "No MIME type"}}).encode()
        transport = ScriptedTransport(
            ok({"id": guid(9), "displayName": "Shop floor"}),
            HttpResponse(415, {}, unsupported),
        )
        info = self.client(transport).group(guid(9))
        self.assertEqual(info, GroupInfo(guid(9), "Shop floor", None))

    def test_rejects_invalid_ids_without_calling_graph(self):
        transport = ScriptedTransport()
        with self.assertRaises(GraphError):
            self.client(transport).group("../users")
        self.assertEqual(transport.sent, [])

    def test_managed_devices_batches_20_and_retries_throttled_parts(self):
        ids = [guid(n) for n in range(1, 23)]

        def answer(request_ids, throttle=(), offset=0):
            responses = []
            for request_id in request_ids:
                if request_id in throttle:
                    responses.append(
                        {
                            "id": request_id,
                            "status": 429,
                            "headers": {"Retry-After": "3"},
                        }
                    )
                else:
                    number = offset + int(request_id)
                    device_id = ids[number - 1]
                    value = [{"id": guid(500), "azureADDeviceId": device_id,
                              "serialNumber": f"SN{number}"}]  # fmt: skip
                    responses.append(
                        {"id": request_id, "status": 200, "body": {"value": value}}
                    )
            return ok({"responses": responses})

        transport = ScriptedTransport(
            answer([str(i) for i in range(1, 21)], throttle={"5"}),
            answer(["5"]),
            answer(["1", "2"], offset=20),
        )
        client = self.client(transport)
        found = client.managed_devices(ids)
        self.assertEqual(len(found), 22)
        self.assertEqual(found[ids[4]].serial_number, "SN5")
        self.assertEqual(self.slept, [3.0])
        self.assertEqual(client.requests, 20 + 1 + 2)
        sent = json.loads(transport.sent[0].body)
        self.assertEqual(len(sent["requests"]), 20)
        self.assertIn("azureADDeviceId", sent["requests"][0]["url"])


# TLS -------------------------------------------------------------------------

OPENSSL = shutil.which("openssl")


def make_inspection_ca(folder: Path) -> tuple[Path, Path, Path]:
    """Create a throwaway root CA and a ``localhost`` certificate it signs.

    Stands in for a proxy that inspects HTTPS. Returns (ca, cert, key) paths.
    """
    ca, ca_key = folder / "ca.crt", folder / "ca.key"
    cert, key, csr = folder / "server.crt", folder / "server.key", folder / "s.csr"
    ext = folder / "server.ext"
    ext.write_text(
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=DNS:localhost\n"
        "subjectKeyIdentifier=hash\n"
        "authorityKeyIdentifier=keyid\n"
    )
    new_key = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]
    commands = [
        [*new_key, "-x509", "-keyout", ca_key, "-out", ca, "-days", "2"]
        + ["-subj", "/CN=ITHub Test Inspection Root"]
        + ["-addext", "basicConstraints=critical,CA:TRUE"]
        + ["-addext", "keyUsage=critical,keyCertSign,cRLSign"]
        + ["-addext", "subjectKeyIdentifier=hash"],
        [*new_key, "-keyout", key, "-out", csr, "-subj", "/CN=localhost"],
    ]
    for args in commands:
        subprocess.run(  # noqa: S603 - fixed arguments, test-only
            [OPENSSL, "req", *map(str, args)], check=True, capture_output=True
        )
    subprocess.run(  # noqa: S603 - fixed arguments, test-only
        [OPENSSL, "x509", "-req", "-in", str(csr), "-CA", str(ca)]
        + ["-CAkey", str(ca_key), "-CAcreateserial", "-days", "2"]
        + ["-extfile", str(ext), "-out", str(cert)],
        check=True,
        capture_output=True,
    )
    return ca, cert, key


class _Ok(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args) -> None:
        pass


class TlsTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    @unittest.skipUnless(OPENSSL, "needs the openssl command")
    def test_ca_file_is_trusted_on_top_of_the_system_store(self):
        ca, cert, key = make_inspection_ca(self.folder)
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Ok)
        server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_tls.load_cert_chain(cert, key)
        server.socket = server_tls.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"https://localhost:{server.server_address[1]}/"

        with self.assertRaises(urllib.error.URLError) as caught:
            urllib.request.urlopen(url, timeout=5, context=tls_context())  # noqa: S310
        self.assertIsInstance(caught.exception.reason, ssl.SSLCertVerificationError)

        context = tls_context(ca)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        with urllib.request.urlopen(
            url, timeout=5, context=context
        ) as reply:  # noqa: S310
            self.assertEqual(reply.read(), b"ok")

        settings = Settings(
            graph_tenant_id="tenant",
            graph_client_id="client",
            graph_client_secret="not-a-real-secret",
            ca_file=ca,
        )
        client = default_graph_client_factory(settings)()
        trusted = client._transport.keywords["context"].get_ca_certs()
        self.assertIn(
            ((("commonName", "ITHub Test Inspection Root"),),),
            [c["subject"] for c in trusted],
        )

    def test_an_unreadable_ca_file_is_a_clear_error(self):
        bad = self.folder / "not-a-cert.crt"
        bad.write_text("hello")
        with self.assertRaisesRegex(ValueError, "ITHUB_CA_FILE"):
            tls_context(bad)
        settings = Settings(
            graph_tenant_id="tenant",
            graph_client_id="client",
            graph_client_secret="not-a-real-secret",
            ca_file=bad,
        )
        with self.assertRaisesRegex(ValueError, "isn't a readable PEM"):
            default_graph_client_factory(settings)

    def test_a_certificate_failure_points_at_the_ca_setting(self):
        failure = urllib.error.URLError(
            ssl.SSLCertVerificationError(
                "certificate verify failed: self-signed certificate in chain"
            )
        )
        request = HttpRequest("GET", "https://graph.microsoft.com/v1.0/groups")
        with (
            mock.patch("urllib.request.urlopen", side_effect=failure),
            self.assertRaisesRegex(GraphError, "set ITHUB_CA_FILE") as caught,
        ):
            urllib_transport(request)
        self.assertIn("self-signed", str(caught.exception))


# Sync ------------------------------------------------------------------------


class IntuneTestCase(DbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.graph = FakeGraph()
        self.clock = [NOW]
        self.sync = IntuneSync(
            self.session_factory, lambda: self.graph, now=lambda: self.clock[0]
        )
        self.group = self.add_group(self.world.org_a, 900)

    def add_group(self, org, n: int) -> IntuneGroup:
        self.graph.add_group(guid(n), f"Group {n}")
        group = IntuneGroup(
            org_id=org.id, object_id=guid(n), label=f"Group {n}",
            display_name=f"Group {n}",
        )  # fmt: skip
        self.session.add(group)
        self.session.commit()
        return group

    def asset(self, tag: str, org=None, **kwargs) -> Asset:
        """An asset tagged with its serial number, as ITHub expects."""
        return add_asset(
            self.session, tag, org or self.world.org_a, self.world.location, **kwargs
        )

    def run_sync(self, **kwargs) -> IntuneSyncRun:
        run = self.sync.run(trigger=SyncTrigger.CLI, **kwargs)
        self.session.expire_all()
        return run

    def device(self, n: int) -> IntuneDevice:
        return self.session.scalar(
            select(IntuneDevice).where(IntuneDevice.entra_object_id == guid(1000 + n))
        )

    def link_of(self, asset: Asset) -> AssetDeviceLink | None:
        return self.session.scalar(
            select(AssetDeviceLink).where(AssetDeviceLink.asset_id == asset.id)
        )


class SyncTests(IntuneTestCase):
    def test_first_sync_links_devices_to_the_asset_tagged_with_their_serial(self):
        asset = self.asset("SN-001")  # dashes, spaces and case are ignored
        self.graph.add_device(guid(900), 1, serial="SN001")
        self.graph.add_device(guid(900), 2, serial="SN999")
        run = self.run_sync()
        self.assertEqual((run.outcome, run.devices, run.error), ("succeeded", 2, None))
        self.assertEqual(run.requests, 2)
        link = self.link_of(asset)
        self.assertEqual(
            (link.device.display_name, link.matched_by), ("PC-001", "serial")
        )
        self.assertEqual(self.device(1).primary_user, "user1@example.com")
        self.assertEqual(self.session.get(IntuneGroup, self.group.id).device_count, 2)
        kinds = self.session.scalars(select(OutboxEvent.event_type)).all()
        self.assertIn("AssetDeviceLinked", kinds)

    def test_details_are_fetched_once_for_new_devices(self):
        self.graph.add_device(guid(900), 1, serial="SN001")
        self.run_sync()
        self.clock[0] += timedelta(hours=6)
        self.run_sync()
        self.assertEqual(self.graph.lookups, [[guid(2001)]])
        self.graph.add_device(guid(900), 2, serial="SN002")
        self.run_sync()
        self.assertEqual(self.graph.lookups[-1], [guid(2002)])
        self.clock[0] += timedelta(days=8)
        self.run_sync()
        self.assertEqual(sorted(self.graph.lookups[-1]), [guid(2001), guid(2002)])

    def test_devices_that_leave_every_group_are_marked_gone(self):
        self.graph.add_device(guid(900), 1)
        self.run_sync()
        self.graph.remove_device(guid(900), 1)
        self.clock[0] += timedelta(hours=1)
        run = self.run_sync()
        self.assertEqual((self.device(1).gone_since, run.devices), (self.clock[0], 0))
        self.graph.add_device(guid(900), 1)
        self.run_sync()
        self.assertIsNone(self.device(1).gone_since)

    def test_non_compliant_since_survives_later_syncs(self):
        self.graph.add_device(guid(900), 1, compliant=False)
        self.run_sync()
        first = self.clock[0]
        self.clock[0] += timedelta(hours=6)
        self.run_sync()
        self.assertEqual(self.device(1).non_compliant_since, first)
        self.graph.groups[guid(900)] = ("Group", [])
        self.graph.add_device(guid(900), 1, compliant=True)
        self.run_sync()
        self.assertIsNone(self.device(1).non_compliant_since)

    def test_graph_failure_keeps_the_previous_snapshot(self):
        self.graph.add_device(guid(900), 1)
        self.run_sync()
        self.graph.fail = GraphAuthError("Graph rejected the app's credentials.", 401)
        self.clock[0] += timedelta(hours=1)
        run = self.run_sync()
        self.assertEqual(run.outcome, "failed")
        self.assertIn("credentials", run.error)
        self.assertIsNone(self.device(1).gone_since)

    def test_returns_none_while_another_run_holds_the_lease(self):
        self.session.add(IntuneSyncRun(trigger="schedule", started_at=NOW))
        self.session.commit()
        self.assertIsNone(self.sync.run(trigger=SyncTrigger.REFRESH))
        self.clock[0] += timedelta(hours=1)  # the lease expired
        self.assertIsNotNone(self.sync.run(trigger=SyncTrigger.REFRESH))

    def test_org_refresh_syncs_only_that_orgs_groups(self):
        self.add_group(self.world.org_b, 901)
        self.graph.add_device(guid(900), 1)
        self.graph.add_device(guid(901), 2)
        self.run_sync(org_id=self.world.org_a.id)
        self.assertIsNotNone(self.device(1))
        self.assertIsNone(self.device(2))

    def test_hand_unlinked_devices_are_not_relinked(self):
        asset = self.asset("SN001")
        self.graph.add_device(guid(900), 1, serial="SN001")
        self.run_sync()
        admin = self.world.principal(self.world.admin)
        IntuneLinkService(self.session, admin).unlink(self.device(1).id)
        self.run_sync()
        self.assertIsNone(self.link_of(asset))
        IntuneLinkService(self.session, admin).link(self.device(1).id, "SN001")
        self.assertEqual(self.link_of(asset).matched_by, "manual")

    def test_serial_links_follow_tag_changes_but_manual_links_stay(self):
        first = self.asset("SN001")
        self.graph.add_device(guid(900), 1, serial="SN001")
        self.graph.add_device(guid(900), 2, serial="SN002")
        second = self.asset("OLD-TAG-7")  # an older tag that isn't the serial
        self.run_sync()
        admin = self.world.principal(self.world.admin)
        IntuneLinkService(self.session, admin).link(self.device(2).id, "OLD-TAG-7")
        first.asset_tag = "SN001-B"  # retagged after a board swap
        self.session.commit()
        self.run_sync()
        self.assertIsNone(self.link_of(first))
        self.assertEqual(self.link_of(second).matched_by, "manual")

    def test_retired_assets_still_match(self):
        retired = self.asset("SN001", status="retired")
        self.graph.add_device(guid(900), 1, serial="SN001")
        self.run_sync()
        self.assertIsNotNone(self.link_of(retired))

    def test_tags_differing_only_by_separators_match_neither(self):
        first = self.asset("SN 001")
        self.graph.add_device(guid(900), 1, serial="SN001")
        self.run_sync()
        self.assertIsNotNone(self.link_of(first))
        second = self.asset("SN-001")
        self.run_sync()  # ambiguous now: the serial link goes, nothing replaces it
        self.assertIsNone(self.link_of(first))
        self.assertIsNone(self.link_of(second))

    def test_scheduled_sync_runs_only_when_due(self):
        def tick():
            return scheduled_sync_if_due(
                self.sync, self.session_factory, interval=timedelta(hours=6),
                now=lambda: self.clock[0],
            )  # fmt: skip

        self.assertIsNotNone(tick())
        self.clock[0] += timedelta(hours=1)
        self.assertIsNone(tick())
        self.clock[0] += timedelta(hours=6)
        self.assertIsNotNone(tick())

    def test_refresh_cooldown_is_per_scope(self):
        self.run_sync(org_id=self.world.org_b.id)
        cooldown = timedelta(minutes=15)

        def available(org_id):
            return refresh_available_at(
                self.session, org_id=org_id, cooldown=cooldown, now=NOW
            )

        self.assertIsNone(available(self.world.org_a.id))
        self.assertEqual(available(self.world.org_b.id), NOW + cooldown)
        self.assertEqual(available(None), NOW + cooldown)


class GroupServiceTests(IntuneTestCase):
    def test_add_checks_the_group_and_records_an_event(self):
        admin = self.world.principal(self.world.admin)
        self.graph.add_group(guid(901), "Org B devices")
        group = IntuneGroupService(self.session, admin).add(
            org_id=self.world.org_b.id, object_id=guid(901).upper(), label="",
            client=self.graph,
        )  # fmt: skip
        self.assertEqual((group.object_id, group.label), (guid(901), "Org B devices"))
        self.assertIn(
            "IntuneGroupAdded",
            self.session.scalars(select(OutboxEvent.event_type)).all(),
        )

    def test_add_rejects_bad_duplicate_and_unknown_groups(self):
        service = IntuneGroupService(
            self.session, self.world.principal(self.world.admin)
        )
        org_id = self.world.org_a.id
        for object_id, expected in (
            ("nope", "Paste the group's object ID"),
            (guid(900), "already mapped"),
            (guid(999), "no group with this object ID"),
        ):
            with (
                self.subTest(object_id=object_id),
                self.assertRaises(ValidationError) as caught,
            ):
                service.add(
                    org_id=org_id, object_id=object_id, label="", client=self.graph
                )
            self.assertIn(expected, caught.exception.errors["object_id"])

    def test_managers_cannot_map_groups(self):
        service = IntuneGroupService(
            self.session, self.world.principal(self.world.manager)
        )
        with self.assertRaises(PermissionDeniedError):
            service.set_active(self.group.id, False)


# Fleet -----------------------------------------------------------------------


class FleetTests(IntuneTestCase):
    def build(self):
        """One asset (or device) in every bucket, in Org A."""
        old = NOW - timedelta(days=60)
        self.asset("SN1")
        self.asset("SN2")
        self.asset("SN3")
        self.asset("SN4")  # no device anywhere
        self.asset("OLD-1")  # an older tag that isn't a serial
        exempt = self.asset("SN5")
        exempt.intune_managed = False
        exempt.intune_exempt_reason = "engineering"
        self.asset("SN6", status="retired")
        self.asset("SN7", status="in_stock")
        self.asset("SN8", org=self.world.org_b)
        self.session.commit()
        self.graph.add_device(guid(900), 1, serial="SN1")
        self.graph.add_device(guid(900), 2, serial="SN2", compliant=False)
        self.graph.add_device(guid(900), 3, serial="SN3", signin=old)
        self.graph.add_device(guid(900), 6, serial="SN6")
        self.graph.add_device(guid(900), 7, serial="SN7")
        self.graph.add_device(guid(900), 8, serial="SN8")  # Org B's asset
        self.graph.add_device(guid(900), 9, serial="SN9")  # no asset
        self.run_sync()

    def service(self, user=None) -> FleetService:
        principal = self.world.principal(user or self.world.manager)
        return FleetService(self.session, principal, stale_days=30, now=lambda: NOW)

    def test_every_asset_and_device_lands_in_one_bucket(self):
        self.build()
        snapshot = self.service().snapshot()
        t = snapshot.totals
        counts = (t.compliant, t.non_compliant, t.stale, t.missing, t.not_managed)
        self.assertEqual(counts, (1, 1, 1, 2, 1))
        self.assertEqual((t.mismatched, t.not_in_ithub), (3, 1))
        self.assertEqual((t.assets, t.expected, t.devices), (6, 5, 7))
        self.assertAlmostEqual(t.coverage, 0.6)
        self.assertEqual([o.name for o in snapshot.orgs_without_groups], ["Org B"])

        def tags(view):
            return [r.asset.asset_tag for r in snapshot.lists[view] if r.asset]

        self.assertEqual(tags(FleetView.NON_COMPLIANT), ["SN2"])
        self.assertEqual(tags(FleetView.STALE), ["SN3"])
        self.assertEqual(tags(FleetView.NOT_IN_INTUNE), ["OLD-1", "SN4"])
        self.assertEqual(
            [r.reason for r in snapshot.lists[FleetView.NOT_IN_INTUNE]],
            ["not_found", "not_found"],
        )
        self.assertEqual(
            sorted(r.reason for r in snapshot.lists[FleetView.MISMATCHED]),
            ["in_stock", "other_org", "retired"],
        )
        self.assertEqual(len(snapshot.lists[FleetView.ALL_DEVICES]), 7)

    def test_segments_cover_the_bar(self):
        self.build()
        parts = segments(self.service().snapshot().totals)
        self.assertAlmostEqual(sum(p.width for p in parts), 100.0)
        self.assertEqual(parts[0].start, 0)

    def test_search_filters_the_lists_but_not_the_counts(self):
        self.build()
        snapshot = self.service().snapshot(q="pc-009")
        self.assertEqual(len(snapshot.lists[FleetView.NOT_IN_ITHUB]), 1)
        self.assertEqual(
            snapshot.lists[FleetView.ALL_DEVICES][0].device.serial_number, "SN9"
        )
        self.assertEqual(snapshot.totals.compliant, 1)

    def test_assets_in_a_left_group_are_missing(self):
        self.build()
        self.graph.remove_device(guid(900), 1)
        self.run_sync()
        rows = self.service().snapshot().lists[FleetView.NOT_IN_INTUNE]
        self.assertIn(
            ("SN1", "left_groups"), [(r.asset.asset_tag, r.reason) for r in rows]
        )

    def test_requires_view_all(self):
        with self.assertRaises(PermissionDeniedError):
            self.service(self.world.user_a)


# Web -------------------------------------------------------------------------


class IntuneAppTestCase(AppTestCase):
    """The app with Graph credentials set and a fake Graph client."""

    def setUp(self) -> None:
        self.graph = FakeGraph()
        self.notifier = RecordingNotifier()
        self.app = create_app(
            make_settings(
                graph_tenant_id="tenant",
                graph_client_id="client",
                graph_client_secret="not-a-real-secret",
                graph_secret_expires=date.today() + timedelta(days=10),
                intune_sync_enabled=False,
            ),
            notifier=self.notifier,
            hasher=FakeHasher(),
            graph_client_factory=lambda: self.graph,
        )
        Base.metadata.create_all(self.app.state.engine)
        self.addCleanup(self.app.state.engine.dispose)
        self.session = self.app.state.session_factory()
        self.addCleanup(self.session.close)
        self.world = World(self.session)

    def add_group(self, org=None, n: int = 900) -> IntuneGroup:
        self.graph.add_group(guid(n), f"Group {n}")
        group = IntuneGroup(
            org_id=(org or self.world.org_a).id, object_id=guid(n),
            label=f"Group {n}", display_name=f"Group {n}",
        )  # fmt: skip
        self.session.add(group)
        self.session.commit()
        return group

    def synced(self) -> None:
        """Run a sync with the app's own sync service."""
        self.app.state.intune_sync.run(trigger=SyncTrigger.CLI)
        self.session.expire_all()

    def device(self, n: int) -> IntuneDevice:
        return self.session.scalar(
            select(IntuneDevice).where(IntuneDevice.entra_object_id == guid(1000 + n))
        )


class FleetPageTests(IntuneAppTestCase):
    def test_nav_shows_fleet_to_it_staff_only(self):
        self.assertIn('href="/fleet"', self.browser("tech1").get("/assets").text)
        page = self.browser("admin1").get("/assets").text
        self.assertIn('href="/admin/intune"', page)
        self.assertNotIn('href="/fleet"', self.browser("user1").get("/assets").text)
        self.assertEqual(self.browser("user1").get("/fleet").status_code, 403)

    def test_fleet_is_hidden_without_credentials(self):
        app = create_app(make_settings(), hasher=FakeHasher())
        Base.metadata.create_all(app.state.engine)
        self.addCleanup(app.state.engine.dispose)
        with app.state.session_factory() as session:
            World(session)
        browser = Browser(app)
        browser.login("tech1")
        self.assertNotIn('href="/fleet"', browser.get("/assets").text)
        self.assertIn("isn&#39;t connected yet", browser.get("/fleet").text)

    def test_empty_state_before_groups_exist(self):
        page = self.browser("admin1").get("/fleet").text
        self.assertIn("Connect your first Intune group", page)

    def test_every_view_renders(self):
        self.add_group()
        add_asset(self.session, "SN1", self.world.org_a, self.world.location)
        add_asset(self.session, "IT-2", self.world.org_a, self.world.location)
        self.graph.add_device(guid(900), 1, serial="SN1", compliant=False)
        self.graph.add_device(guid(900), 2, serial="SN2")
        self.synced()
        browser = self.browser("tech1")
        page = browser.get("/fleet").text
        self.assertIn("Fleet health", page)
        self.assertIn("50.0%", page)  # coverage: 1 of 2 expected assets
        self.assertIn('class="seg-bar"', page)
        for view in FleetView:
            with self.subTest(view=view):
                response = browser.get(
                    f"/fleet?view={view.value}&org_id={self.world.org_a.id}"
                )
                self.assertEqual(response.status_code, 200)
        self.assertIn("PC-001", browser.get("/fleet?view=non_compliant").text)
        self.assertIn("PC-002", browser.get("/fleet?view=not_in_ithub").text)
        self.assertIn(
            "Serial not found in Intune", browser.get("/fleet?view=not_in_intune").text
        )
        self.assertNotIn("PC-002", browser.get("/fleet?view=devices&q=pc-001").text)

    def test_htmx_filter_returns_the_partial(self):
        self.add_group()
        response = self.browser("tech1").get(
            "/fleet?view=devices",
            headers={"HX-Request": "true", "HX-Target": "fleet-results"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("<html", response.text)
        self.assertIn('aria-current="page"', response.text)

    def test_refresh_runs_once_then_cools_down(self):
        self.add_group()
        self.graph.add_device(guid(900), 1)
        browser = self.browser("tech1")
        browser.get("/fleet")
        response = browser.post("/fleet/refresh", {"org_id": str(self.world.org_a.id)})
        self.assertEqual(
            response.headers["location"], f"/fleet?org_id={self.world.org_a.id}"
        )
        runs = self.session.scalars(select(IntuneSyncRun)).all()
        self.assertEqual(
            [(r.trigger, r.outcome) for r in runs], [("refresh", "succeeded")]
        )
        self.assertIn("Refresh started", browser.get("/fleet").text)
        browser.post("/fleet/refresh", {"org_id": str(self.world.org_a.id)})
        self.assertIn("You can refresh again at", browser.get("/fleet").text)
        self.assertEqual(len(self.session.scalars(select(IntuneSyncRun)).all()), 1)

    def test_users_cannot_refresh(self):
        browser = self.browser("user1")
        self.assertEqual(browser.post("/fleet/refresh").status_code, 403)


class DevicePageTests(IntuneAppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.add_group()
        self.graph.add_device(guid(900), 1, serial="SN1")
        self.synced()
        self.device_id = self.device(1).id
        self.asset = add_asset(
            self.session, "IT-77", self.world.org_a, self.world.location
        )

    def test_shows_the_device(self):
        page = self.browser("tech1").get(f"/fleet/devices/{self.device_id}").text
        self.assertIn("PC-001", page)
        self.assertIn("user1@example.com", page)
        self.assertIn(f"/assets/new?from_device={self.device_id}", page)

    def test_link_and_unlink_by_hand(self):
        browser = self.browser("tech1")
        browser.get(f"/fleet/devices/{self.device_id}")
        url = f"/fleet/devices/{self.device_id}"
        self.assertEqual(
            browser.post(url + "/link", {"asset_tag": "nope"}).status_code, 422
        )
        response = browser.post(url + "/link", {"asset_tag": "it-77"})
        self.assertEqual(response.status_code, 303)
        asset_page = f"/assets/{self.asset.id}"
        self.assertEqual(response.headers["location"], asset_page + "?tab=intune")
        self.assertEqual(
            browser.get(url).headers["location"], asset_page + "?tab=intune"
        )
        page = browser.get(asset_page).text
        self.assertIn("Linked by hand", page)
        self.assertIn("PC-001", page)
        response = browser.post(url + "/unlink")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], asset_page)
        self.assertEqual(browser.get(url).status_code, 200)  # its own page again
        self.session.expire_all()
        self.assertIsNone(self.device(1).link)
        self.assertFalse(self.device(1).auto_match)

    def test_create_asset_from_device_prefills_and_links(self):
        browser = self.browser("tech1")
        page = browser.get(f"/assets/new?from_device={self.device_id}").text
        self.assertRegex(page, r'name="asset_tag"[^>]*value="SN1"')
        self.assertIn('value="Latitude 7450"', page)
        self.assertIn("which is how ITHub matches it to Intune", page)
        response = browser.post(
            "/assets/new",
            {
                "from_device": str(self.device_id),
                "asset_tag": "SN1",
                "name": "Latitude 7450",
                "status": "deployed",
                "org_id": str(self.world.org_a.id),
                "location_id": str(self.world.location.id),
            },
        )
        self.assertEqual(response.status_code, 303)
        self.session.expire_all()
        self.assertEqual(self.device(1).link.asset.asset_tag, "SN1")

    def test_users_cannot_see_devices(self):
        response = self.browser("user1").get(f"/fleet/devices/{self.device_id}")
        self.assertEqual(response.status_code, 403)


class AssetIntuneTests(IntuneAppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.add_group()
        self.asset = add_asset(
            self.session, "IT-5", self.world.org_a, self.world.location
        )

    def test_detail_panel_shows_status(self):
        page = self.browser("tech1").get(f"/assets/{self.asset.id}").text
        self.assertIn("Not in Intune", page)
        self.assertNotIn(
            "Not in Intune", self.browser("user1").get(f"/assets/{self.asset.id}").text
        )

    def test_mark_not_managed_needs_a_reason(self):
        browser = self.browser("tech1")
        url = f"/assets/{self.asset.id}/intune"
        self.assertEqual(browser.get(url).status_code, 200)
        data = {
            "intune": "not_managed",
            "version": "1",
            "next": "/fleet?view=not_in_intune",
        }
        self.assertEqual(browser.post(url, data).status_code, 422)
        response = browser.post(url, {**data, "intune_exempt_reason": "engineering"})
        self.assertEqual(response.headers["location"], "/fleet?view=not_in_intune")
        self.session.expire_all()
        asset = self.session.get(Asset, self.asset.id)
        self.assertEqual(
            (asset.intune_managed, asset.intune_exempt_reason), (False, "engineering")
        )
        self.dispatch()
        page = browser.get(f"/assets/{self.asset.id}").text
        self.assertIn("marked it not managed by Intune", page)
        stale = browser.post(url, {"intune": "expected", "version": "1"})
        self.assertEqual(stale.status_code, 409)

    def test_next_must_stay_on_site(self):
        browser = self.browser("tech1")
        url = f"/assets/{self.asset.id}/intune"
        browser.get(url)
        response = browser.post(
            url,
            {"intune": "expected", "version": "1", "next": "https://evil.example"},
        )
        self.assertEqual(response.headers["location"], "/")

    def test_users_cannot_change_it(self):
        url = f"/assets/{self.asset.id}/intune"
        self.assertEqual(self.browser("user1").get(url).status_code, 403)


class AdminIntuneTests(IntuneAppTestCase):
    def test_page_lists_setup_and_expiry_warning(self):
        page = self.browser("admin1").get("/admin/intune").text
        self.assertIn("The client secret expires in 10 days", page)
        self.assertNotIn("not-a-real-secret", page)
        self.assertEqual(self.browser("tech1").get("/admin/intune").status_code, 403)

    def test_check_then_add_a_group(self):
        self.graph.add_group(guid(905), "Finance laptops")
        browser = self.browser("admin1")
        browser.get("/admin/intune")
        data = {"org_id": str(self.world.org_b.id), "object_id": guid(905)}
        checked = browser.post("/admin/intune/groups", {**data, "mode": "check"})
        self.assertIn("Found “Finance laptops”", checked.text)
        self.assertIn('value="Finance laptops"', checked.text)
        self.assertEqual(self.session.scalars(select(IntuneGroup)).all(), [])
        added = browser.post(
            "/admin/intune/groups", {**data, "mode": "add", "label": "Finance"}
        )
        self.assertEqual(added.status_code, 303)
        group = self.session.scalar(select(IntuneGroup))
        self.assertEqual((group.label, group.org_id), ("Finance", self.world.org_b.id))
        self.assertIn("Finance", browser.get("/admin/intune").text)

    def test_unknown_group_is_a_form_error(self):
        browser = self.browser("admin1")
        browser.get("/admin/intune")
        response = browser.post(
            "/admin/intune/groups",
            {"org_id": str(self.world.org_a.id), "object_id": guid(404), "mode": "add"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn("no group with this object ID", response.text)

    def test_deactivate_and_sync_now(self):
        group = self.add_group()
        self.graph.add_device(guid(900), 1)
        browser = self.browser("admin1")
        browser.get("/admin/intune")
        self.assertEqual(browser.post("/admin/intune/sync").status_code, 303)
        self.assertIsNotNone(self.device(1))
        page = browser.get("/admin/intune").text
        self.assertIn("Succeeded", page)
        browser.post(f"/admin/intune/groups/{group.id}/active", {})
        self.session.expire_all()
        self.assertFalse(self.session.get(IntuneGroup, group.id).active)


class IntuneCsvTests(IntuneAppTestCase):
    def test_export_and_import_the_intune_columns(self):
        asset = add_asset(self.session, "IT-9", self.world.org_a, self.world.location)
        asset.intune_managed = False
        asset.intune_exempt_reason = "offline"
        self.session.commit()
        browser = self.browser("tech1")
        export = browser.get("/assets/export.csv").text.splitlines()
        self.assertIn("intune,intune_reason", export[0])
        self.assertIn("not_managed,offline", export[1])


if __name__ == "__main__":
    unittest.main()
