"""Tests for migrations, the CLI, settings, password hashing and the app lifespan."""

import asyncio
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import inspect

from ithub import cli
from ithub.auth.passwords import Argon2Hasher
from ithub.config import Settings
from ithub.db.engine import make_engine
from ithub.db.models import Base
from ithub.main import create_app, run_dispatcher
from tests.fixtures.support import TEST_SECRET, make_settings

REPO_ROOT = Path(__file__).resolve().parent.parent
ALEMBIC_INI = str(REPO_ROOT / "alembic.ini")


class TempDatabaseTestCase(unittest.TestCase):
    """Provides a throwaway SQLite file (migrations need a real file)."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.url = f"sqlite:///{Path(directory.name) / 'test.db'}"
        self.settings = Settings(database_url=self.url)


class MigrationTests(TempDatabaseTestCase):
    def test_upgrade_head_matches_models(self):
        cli.run_migrations(self.url, ALEMBIC_INI, configure_logging=False)
        engine = make_engine(self.url)
        self.addCleanup(engine.dispose)
        with engine.connect() as connection:
            diff = compare_metadata(
                MigrationContext.configure(connection), Base.metadata
            )
            tables = set(inspect(connection).get_table_names())
        self.assertEqual(diff, [], f"models and migrations differ: {diff}")
        self.assertTrue(set(Base.metadata.tables) <= tables)

    def test_missing_config(self):
        with self.assertRaises(FileNotFoundError):
            cli.run_migrations(self.url, "does-not-exist.ini")


class CliTests(TempDatabaseTestCase):
    def run_cli(self, argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch("sys.stdout", out),
            mock.patch("sys.stderr", err),
            mock.patch("sys.stdin", io.StringIO(stdin)),
            mock.patch("logging.config.fileConfig") as file_config,
        ):
            code = cli.main(argv, settings=self.settings)
        self.file_config_calls = file_config.call_count
        return code, out.getvalue(), err.getvalue()

    def test_migrate_then_create_admin(self):
        code, out, _ = self.run_cli(["migrate", "--config", ALEMBIC_INI])
        self.assertEqual((code, out.strip()), (0, "Database is up to date."))
        self.assertEqual(self.file_config_calls, 1)  # CLI applies alembic.ini logging

        with mock.patch("ithub.cli.Argon2Hasher") as hasher_class:
            hasher_class.return_value.hash.side_effect = lambda p: f"fake${p}"
            code, out, _ = self.run_cli(
                ["create-admin", "--username", "Root", "--password-stdin"],
                stdin="a long admin password\n",
            )
        self.assertEqual(code, 0)
        self.assertIn("Created administrator account 'root'", out)

        code, _, err = self.run_cli(
            ["create-admin", "--username", "root", "--password-stdin"], stdin="short\n"
        )
        self.assertEqual(code, 1)
        self.assertIn("username:", err)
        self.assertIn("password:", err)

    def test_create_admin_prompts_and_checks_confirmation(self):
        with mock.patch(
            "getpass.getpass", side_effect=["first password", "second password"]
        ):
            code, _, err = self.run_cli(["create-admin", "--username", "root"])
        self.assertEqual(code, 1)
        self.assertIn("do not match", err)

    def test_migrate_with_missing_config(self):
        code, _, err = self.run_cli(["migrate", "--config", "nope.ini"])
        self.assertEqual(code, 1)
        self.assertIn("not found", err)

    def test_intune_sync(self):
        code, _, err = self.run_cli(["intune-sync"])
        self.assertEqual(code, 1)
        self.assertIn("isn't connected", err)

        from tests.test_intune import FakeGraph

        self.settings = Settings(
            database_url=self.url,
            graph_tenant_id="tenant",
            graph_client_id="client",
            graph_client_secret="not-a-real-secret",
        )
        graph = FakeGraph()
        with mock.patch(
            "ithub.main.default_graph_client_factory", return_value=lambda: graph
        ):
            code, _, err = self.run_cli(["intune-sync"])
            self.assertEqual(code, 1)
            self.assertIn("ithub migrate", err)
            self.run_cli(["migrate", "--config", ALEMBIC_INI])
            code, out, _ = self.run_cli(["intune-sync"])
        self.assertEqual(code, 0)
        self.assertIn("Synced 0 devices", out)

    def test_intune_sync_with_an_unreadable_ca_file(self):
        bad = Path(self.url.removeprefix("sqlite:///")).with_name("bad-ca.crt")
        bad.write_text("hello")
        self.settings = Settings(
            database_url=self.url,
            graph_tenant_id="tenant",
            graph_client_id="client",
            graph_client_secret="not-a-real-secret",
            ca_file=bad,
        )
        code, _, err = self.run_cli(["intune-sync"])
        self.assertEqual(code, 1)
        self.assertIn("ITHUB_CA_FILE", err)

    def test_parser_requires_command(self):
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            cli.build_parser().parse_args([])


class SettingsTests(unittest.TestCase):
    def test_graph_settings_from_the_environment(self):
        blank = {
            "ITHUB_GRAPH_TENANT_ID": "",
            "ITHUB_GRAPH_CLIENT_ID": "",
            "ITHUB_GRAPH_CLIENT_SECRET": "",
            "ITHUB_GRAPH_SECRET_EXPIRES": "",
        }
        with mock.patch.dict("os.environ", blank):
            settings = Settings()
        self.assertIsNone(settings.graph_secret_expires)
        self.assertFalse(settings.graph_configured)
        filled = {
            "ITHUB_GRAPH_TENANT_ID": "tenant",
            "ITHUB_GRAPH_CLIENT_ID": "client",
            "ITHUB_GRAPH_CLIENT_SECRET": "not-a-real-secret",
            "ITHUB_GRAPH_SECRET_EXPIRES": "2027-06-30",
        }
        with mock.patch.dict("os.environ", filled):
            settings = Settings()
        self.assertTrue(settings.graph_configured)
        self.assertEqual(settings.graph_secret_expires.isoformat(), "2027-06-30")
        self.assertNotIn("not-a-real-secret", repr(settings))

    def test_ca_file_from_the_environment(self):
        with mock.patch.dict("os.environ", {"ITHUB_CA_FILE": ""}):
            self.assertIsNone(Settings().ca_file)
        with tempfile.NamedTemporaryFile(suffix=".crt") as handle:
            with mock.patch.dict("os.environ", {"ITHUB_CA_FILE": handle.name}):
                self.assertEqual(Settings().ca_file, Path(handle.name))
        with (
            mock.patch.dict("os.environ", {"ITHUB_CA_FILE": "/no/such/ca.crt"}),
            self.assertRaisesRegex(ValueError, "ca_file"),
        ):
            Settings()

    def test_secret_key_is_required_to_serve(self):
        with self.assertRaises(RuntimeError):
            Settings(secret_key=None).require_secret_key()
        with self.assertRaises(RuntimeError):
            Settings(secret_key="short").require_secret_key()
        self.assertEqual(
            Settings(secret_key=TEST_SECRET).require_secret_key(), TEST_SECRET
        )

    def test_create_app_refuses_to_start_without_secret(self):
        with self.assertRaises(RuntimeError):
            create_app(Settings(database_url="sqlite://", secret_key=None))

    def test_reads_environment(self):
        with mock.patch.dict(
            "os.environ",
            {"ITHUB_DATABASE_URL": "sqlite:///x.db", "ITHUB_COOKIE_SECURE": "true"},
        ):
            settings = Settings()
        self.assertEqual(settings.database_url, "sqlite:///x.db")
        self.assertTrue(settings.cookie_secure)
        self.assertNotIn(TEST_SECRET, repr(Settings(secret_key=TEST_SECRET)))


class PasswordHasherTests(unittest.TestCase):
    def test_argon2_round_trip(self):
        hasher = Argon2Hasher()
        hashed = hasher.hash("a long password here")
        self.assertTrue(hashed.startswith("$argon2id$"))
        self.assertTrue(hasher.verify(hashed, "a long password here"))
        self.assertFalse(hasher.verify(hashed, "wrong password"))
        self.assertFalse(hasher.verify("not-a-hash", "x"))
        self.assertFalse(hasher.needs_rehash(hashed))
        self.assertTrue(hasher.needs_rehash("not-a-hash"))


class LifespanTests(unittest.TestCase):
    def test_background_dispatcher_runs_and_stops(self):
        app = create_app(make_settings(dispatcher_enabled=True, dispatch_interval=0.01))
        Base.metadata.create_all(app.state.engine)
        with mock.patch.object(
            app.state.dispatcher,
            "dispatch_pending",
            wraps=app.state.dispatcher.dispatch_pending,
        ) as spy:
            with TestClient(app) as client:
                self.assertEqual(client.get("/healthz").status_code, 200)
                for _ in range(200):
                    if spy.call_count:
                        break
                    asyncio.run(asyncio.sleep(0.01))
        self.assertGreaterEqual(spy.call_count, 1)

    def test_dispatcher_loop_survives_errors(self):
        dispatcher = mock.Mock()
        stop = asyncio.Event()
        calls = []

        def failing():
            calls.append(1)
            if len(calls) >= 2:
                stop.set()
            raise RuntimeError("boom")

        dispatcher.dispatch_pending.side_effect = failing
        with self.assertLogs("ithub.main", "ERROR"):
            asyncio.run(run_dispatcher(dispatcher, 0.001, stop))
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
