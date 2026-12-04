"""Tests of the Microsoft Graph adapter with a fake transport (no network)."""

import io
import json
import unittest
import urllib.error
from datetime import datetime
from unittest import mock

from ithub.domain.connectivity import DeviceInventoryError
from ithub.integrations.graph import (
    GRAPH_ROOT,
    GraphClient,
    GraphUnavailableError,
    UrllibTransport,
    parse_graph_time,
)

GROUP = "620f4e42-17bf-41e0-af23-45c913e9d6bd"
GROUP_2 = "00000000-0000-4000-8000-000000000002"
TOKEN_URL = "https://login.microsoftonline.com/tenant.example/oauth2/v2.0/token"


class FakeTransport:
    """Answers token and Graph requests from canned pages, recording calls."""

    def __init__(self, pages=None, token_answer=None):
        # Intune's device list answers empty unless a test says otherwise.
        self.pages = {MANAGED: {"value": []}, **(pages or {})}
        self.token_answer = token_answer or {"access_token": "tok", "expires_in": 3600}
        self.token_calls = 0
        self.gets: list[tuple[str, dict]] = []

    def post_form(self, url, data):
        assert url == TOKEN_URL, url
        assert data["grant_type"] == "client_credentials"
        self.token_calls += 1
        if isinstance(self.token_answer, Exception):
            raise self.token_answer
        return self.token_answer

    def get_json(self, url, headers):
        self.gets.append((url, dict(headers)))
        for prefix, answer in self.pages.items():
            if url.startswith(prefix):
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise AssertionError(f"unexpected GET {url}")


MEMBERS = f"{GRAPH_ROOT}/groups/{GROUP}/transitiveMembers/"
MEMBERS_2 = f"{GRAPH_ROOT}/groups/{GROUP_2}/transitiveMembers/"
MANAGED = f"{GRAPH_ROOT}/deviceManagement/managedDevices"


def client(transport, clock=None):
    return GraphClient(
        "tenant.example",
        "client-id",
        "s3cret",
        transport=transport,
        monotonic=clock or (lambda: 0.0),
    )


class ParseTimeTests(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(
            parse_graph_time("2026-12-03T10:15:30.1234567Z"),
            datetime(2026, 12, 3, 10, 15, 30, 123456),
        )
        self.assertEqual(
            parse_graph_time("2026-12-03T12:00:00+02:00"),
            datetime(2026, 12, 3, 10, 0, 0),
        )
        self.assertEqual(
            parse_graph_time("2026-12-03T10:00:00"), datetime(2026, 12, 3, 10)
        )
        for value in (None, "", 5, "garbage", "0001-01-01T00:00:00Z"):
            with self.subTest(value=value):
                self.assertIsNone(parse_graph_time(value))


class GraphClientTests(unittest.TestCase):
    def test_reads_members_and_joins_intune_check_ins(self):
        transport = FakeTransport(
            {
                MEMBERS: {
                    "value": [
                        {
                            "id": "obj-1",
                            "deviceId": "DEV-1",
                            "displayName": "LAP-001",
                            "operatingSystem": "Windows",
                            "approximateLastSignInDateTime": "2026-11-01T00:00:00Z",
                        },
                        {
                            "id": "obj-2",
                            "deviceId": "dev-2",
                            "displayName": "LAP-002",
                            "approximateLastSignInDateTime": "2026-11-20T00:00:00Z",
                        },
                        "not a device",
                    ]
                },
                MANAGED: {
                    "value": [
                        {
                            "azureADDeviceId": "dev-1",
                            "lastSyncDateTime": "2026-12-02T00:00:00Z",
                            "complianceState": "compliant",
                        },
                        {  # an older duplicate enrolment of the same device
                            "azureADDeviceId": "dev-1",
                            "lastSyncDateTime": "2026-10-01T00:00:00Z",
                            "complianceState": "noncompliant",
                        },
                        {"azureADDeviceId": "", "lastSyncDateTime": "x"},
                    ]
                },
            }
        )
        read = client(transport).read_groups([GROUP])
        self.assertEqual(read.failed_groups, {})
        first, second = read.devices
        self.assertEqual(
            (first.device_id, first.object_id, first.display_name),
            ("DEV-1", "obj-1", "LAP-001"),
        )
        self.assertEqual(first.group_id, GROUP)
        self.assertEqual(first.last_check_in, datetime(2026, 12, 2))
        self.assertEqual(first.compliance, "compliant")
        self.assertEqual(first.operating_system, "Windows")
        # Not managed by Intune: fall back to the Entra sign-in time.
        self.assertEqual(second.last_check_in, datetime(2026, 11, 20))
        self.assertEqual(second.compliance, "")
        member_url = next(url for url, _ in transport.gets if url.startswith(MEMBERS))
        self.assertIn("$select=id,deviceId,displayName", member_url)
        self.assertIn("$top=999", member_url)
        self.assertEqual(transport.gets[0][1]["Authorization"], "Bearer tok")

    def test_reads_each_group_and_intune_once(self):
        transport = FakeTransport(
            {
                MEMBERS: {"value": [{"deviceId": "d1", "displayName": "A"}]},
                MEMBERS_2: {"value": [{"deviceId": "d2", "displayName": "B"}]},
            }
        )
        read = client(transport).read_groups([GROUP, GROUP_2])
        self.assertEqual(
            [(d.display_name, d.group_id) for d in read.devices],
            [("A", GROUP), ("B", GROUP_2)],
        )
        self.assertEqual(sum(url.startswith(MANAGED) for url, _ in transport.gets), 1)

    def test_no_groups_means_no_calls(self):
        transport = FakeTransport()
        read = client(transport).read_groups([])
        self.assertEqual((read.devices, read.failed_groups), ((), {}))
        self.assertEqual((transport.token_calls, transport.gets), (0, []))

    def test_follows_next_links_and_reuses_the_token(self):
        page2 = f"{GRAPH_ROOT}/groups/{GROUP}/next-page"
        transport = FakeTransport(
            {
                page2: {"value": [{"deviceId": "d2", "displayName": "B"}]},
                MEMBERS: {
                    "value": [{"deviceId": "d1", "displayName": "A"}],
                    "@odata.nextLink": page2,
                },
            }
        )
        graph = client(transport)
        self.assertEqual(
            [d.display_name for d in graph.read_groups([GROUP]).devices], ["A", "B"]
        )
        graph.read_groups([GROUP])
        self.assertEqual(transport.token_calls, 1)

    def test_token_is_renewed_before_it_expires(self):
        now = [0.0]
        transport = FakeTransport(
            {MEMBERS: {"value": []}},
            token_answer={"access_token": "tok", "expires_in": 120},
        )
        graph = client(transport, clock=lambda: now[0])
        graph.read_groups([GROUP])
        now[0] = 59.0
        graph.read_groups([GROUP])
        self.assertEqual(transport.token_calls, 1)
        now[0] = 61.0  # inside the 60 s safety margin
        graph.read_groups([GROUP])
        self.assertEqual(transport.token_calls, 2)

    def test_one_failing_group_does_not_hide_the_others(self):
        transport = FakeTransport(
            {
                MEMBERS: GraphUnavailableError("x", 403),
                MEMBERS_2: {"value": [{"deviceId": "d2", "displayName": "B"}]},
            }
        )
        read = client(transport).read_groups([GROUP, GROUP_2])
        self.assertEqual([d.display_name for d in read.devices], ["B"])
        self.assertEqual(list(read.failed_groups), [GROUP])
        self.assertIn("GroupMember.Read.All", read.failed_groups[GROUP])

    def test_group_level_failures(self):
        cases = [
            (
                {"value": [], "@odata.nextLink": "https://evil.example/steal"},
                "unexpected link",
            ),
            (GraphUnavailableError("Microsoft answered HTTP 429.", 429), "HTTP 429"),
            (GraphUnavailableError("Microsoft answered HTTP 404.", 404), "HTTP 404"),
        ]
        for answer, message in cases:
            with self.subTest(message=message):
                transport = FakeTransport({MEMBERS: answer})
                read = client(transport).read_groups([GROUP])
                self.assertIn(message, read.failed_groups[GROUP])
                self.assertFalse(
                    any("evil.example" in url for url, _ in transport.gets)
                )

    def test_endless_paging_stops(self):
        transport = FakeTransport(
            {MEMBERS: {"value": [], "@odata.nextLink": MEMBERS + "again"}}
        )
        with mock.patch("ithub.integrations.graph.MAX_PAGES", 3):
            read = client(transport).read_groups([GROUP])
        self.assertIn("too many pages", read.failed_groups[GROUP])
        self.assertEqual(sum(url.startswith(MEMBERS) for url, _ in transport.gets), 3)

    def test_failing_intune_device_list_fails_the_read(self):
        for status in (429, 500, 503):
            with self.subTest(status=status):
                transport = FakeTransport({MANAGED: GraphUnavailableError("x", status)})
                with self.assertRaises(GraphUnavailableError) as ctx:
                    client(transport).read_groups([GROUP])
                self.assertEqual(ctx.exception.status, status)

    def test_bad_credentials_explain_what_to_check(self):
        transport = FakeTransport(token_answer=GraphUnavailableError("x", 401))
        with self.assertRaisesRegex(GraphUnavailableError, "client secret") as ctx:
            client(transport).read_groups([GROUP])
        self.assertEqual(ctx.exception.status, 401)
        self.assertIsInstance(ctx.exception, DeviceInventoryError)

    def test_other_token_failures_pass_through(self):
        transport = FakeTransport(token_answer=GraphUnavailableError("down", 503))
        with self.assertRaisesRegex(GraphUnavailableError, "down"):
            client(transport).read_groups([GROUP])

    def test_missing_access_token(self):
        transport = FakeTransport(token_answer={"expires_in": "soon"})
        with self.assertRaisesRegex(GraphUnavailableError, "no access token"):
            client(transport).read_groups([GROUP])

    def test_unauthorized_drops_the_cached_token(self):
        transport = FakeTransport({MEMBERS: GraphUnavailableError("x", 401)})
        graph = client(transport)
        for _ in range(2):
            self.assertIn(GROUP, graph.read_groups([GROUP]).failed_groups)
        self.assertEqual(transport.token_calls, 2)

    def test_invalid_ids_are_rejected(self):
        with self.assertRaises(ValueError):
            GraphClient("bad/tenant", "c", "s", transport=FakeTransport())
        with self.assertRaises(ValueError):
            client(FakeTransport()).read_groups(["not-a-guid"])

    def test_logs_counts_but_never_device_names(self):
        transport = FakeTransport(
            {MEMBERS: {"value": [{"deviceId": "d1", "displayName": "JANE-DOE-PC"}]}}
        )
        with self.assertLogs("ithub.integrations.graph", "INFO") as logs:
            client(transport).read_groups([GROUP])
        output = "\n".join(logs.output)
        self.assertIn("Read 1 devices from 1 groups (0 failed)", output)
        self.assertNotIn("JANE", output)


class UrllibTransportTests(unittest.TestCase):
    def _answer(self, body: bytes):
        response = mock.MagicMock()
        response.__enter__.return_value = io.BytesIO(body)
        return response

    def test_get_and_post(self):
        transport = UrllibTransport(timeout=5)
        with mock.patch(
            "urllib.request.urlopen", return_value=self._answer(b'{"value": []}')
        ) as urlopen:
            self.assertEqual(
                transport.get_json("https://graph.example/x", {"A": "b"}), {"value": []}
            )
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("A"), "b")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 5)
        with mock.patch(
            "urllib.request.urlopen", return_value=self._answer(b'{"ok": 1}')
        ) as urlopen:
            transport.post_form("https://login.example/t", {"k": "v w"})
        request = urlopen.call_args.args[0]
        self.assertEqual((request.method, request.data), ("POST", b"k=v+w"))

    def test_https_only(self):
        with self.assertRaises(ValueError):
            UrllibTransport().get_json("http://graph.example/x", {})

    def test_failures_become_graph_errors(self):
        http_error = urllib.error.HTTPError(
            "https://x", 429, "Too Many", {}, io.BytesIO(b"")
        )
        self.addCleanup(http_error.close)
        cases = [
            (http_error, 429),
            (urllib.error.URLError("dns"), None),
            (TimeoutError(), None),
        ]
        for error, status in cases:
            with self.subTest(error=type(error).__name__):
                with mock.patch("urllib.request.urlopen", side_effect=error):
                    with self.assertRaises(GraphUnavailableError) as ctx:
                        UrllibTransport().get_json("https://x/y", {})
                self.assertEqual(ctx.exception.status, status)

    def test_unreadable_answers(self):
        for body in (b"not json", json.dumps([1, 2]).encode()):
            with self.subTest(body=body):
                with mock.patch(
                    "urllib.request.urlopen", return_value=self._answer(body)
                ):
                    with self.assertRaisesRegex(GraphUnavailableError, "couldn't read"):
                        UrllibTransport().get_json("https://x/y", {})


if __name__ == "__main__":
    unittest.main()
