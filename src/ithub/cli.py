"""Command-line entry point: ``ithub migrate``, ``create-admin`` and ``intune-sync``."""

import argparse
import getpass
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from sqlalchemy.exc import OperationalError

from ithub import __version__
from ithub.auth.passwords import Argon2Hasher
from ithub.config import Settings
from ithub.db.engine import make_engine, make_session_factory
from ithub.services.common import ValidationError
from ithub.services.users import create_admin_account


def run_migrations(
    database_url: str,
    config_path: str = "alembic.ini",
    *,
    configure_logging: bool = True,
) -> None:
    """Upgrade the database at ``database_url`` to the latest schema revision.

    ``configure_logging=False`` leaves the process's logging setup untouched
    (alembic.ini's logging section is otherwise applied).
    """
    from alembic import command
    from alembic.config import Config

    if not Path(config_path).is_file():
        raise FileNotFoundError(f"Alembic config not found: {config_path}")
    config = Config(config_path)
    config.set_main_option("sqlalchemy.url", database_url)
    config.attributes["configure_logger"] = configure_logging
    command.upgrade(config, "head")


def _read_password(prompt: Callable[[str], str], from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    first = prompt("Password: ")
    if prompt("Confirm password: ") != first:
        raise ValueError("Passwords do not match.")
    return first


def _create_admin(args: argparse.Namespace, settings: Settings) -> int:
    try:
        password = _read_password(getpass.getpass, args.password_stdin)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    engine = make_engine(settings.database_url)
    try:
        with make_session_factory(engine)() as session:
            user = create_admin_account(
                session,
                Argon2Hasher(),
                username=args.username,
                display_name=args.display_name or args.username,
                password=password,
            )
    except ValidationError as exc:
        for field, message in exc.errors.items():
            print(f"{field}: {message}", file=sys.stderr)
        return 1
    except OperationalError:
        print(
            "The database is not set up yet. Run `ithub migrate` first.",
            file=sys.stderr,
        )
        return 1
    finally:
        engine.dispose()
    print(f"Created administrator account '{user.username}'.")
    return 0


def _intune_sync(settings: Settings) -> int:
    """Sync every active Intune group now and print what happened."""
    from ithub.main import default_graph_client_factory
    from ithub.services.intune import IntuneSync, SyncTrigger

    try:
        factory = default_graph_client_factory(settings)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    if factory is None:
        print(
            "Intune isn't connected: set ITHUB_GRAPH_TENANT_ID, "
            "ITHUB_GRAPH_CLIENT_ID and ITHUB_GRAPH_CLIENT_SECRET.",
            file=sys.stderr,
        )
        return 1
    engine = make_engine(settings.database_url)
    try:
        sync = IntuneSync(
            make_session_factory(engine),
            factory,
        )
        run = sync.run(trigger=SyncTrigger.CLI)
    except OperationalError:
        print(
            "The database is not set up yet. Run `ithub migrate` first.",
            file=sys.stderr,
        )
        return 1
    finally:
        engine.dispose()
    if run is None:
        print("Another sync is running. Try again in a few minutes.", file=sys.stderr)
        return 1
    if run.error:
        print(f"Sync failed: {run.error}", file=sys.stderr)
        return 1
    print(
        f"Synced {run.devices} devices: {run.changes} changes, "
        f"{run.requests} Graph requests."
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser for the ``ithub`` command."""
    parser = argparse.ArgumentParser(
        prog="ithub", description="ITHub administration commands."
    )
    parser.add_argument("--version", action="version", version=f"ithub {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    migrate = commands.add_parser(
        "migrate", help="Upgrade the database schema to the latest."
    )
    migrate.add_argument("--config", default="alembic.ini", help="Path to alembic.ini.")

    admin = commands.add_parser("create-admin", help="Create an administrator account.")
    admin.add_argument("--username", required=True)
    admin.add_argument("--display-name", default="")
    admin.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the password from standard input instead of prompting.",
    )
    commands.add_parser(
        "intune-sync", help="Read every active Intune group from Graph now."
    )
    return parser


def main(argv: Sequence[str] | None = None, settings: Settings | None = None) -> int:
    """Run the CLI and return a process exit code."""
    args = build_parser().parse_args(argv)
    settings = settings or Settings()
    if args.command == "migrate":
        try:
            run_migrations(settings.database_url, args.config)
        except FileNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print("Database is up to date.")
        return 0
    if args.command == "intune-sync":
        return _intune_sync(settings)
    return _create_admin(args, settings)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
