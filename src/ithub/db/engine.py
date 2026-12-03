"""SQLAlchemy engine and session factory construction."""

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

_IN_MEMORY_URLS = frozenset({"sqlite://", "sqlite:///:memory:"})


def _casefold(value: object) -> object:
    """Unicode-aware case folding for SQL (SQLite's lower() only folds ASCII)."""
    return value.casefold() if isinstance(value, str) else value


def _apply_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
    """Enable FK enforcement, WAL, a busy timeout and the casefold() function."""
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()
    dbapi_connection.create_function("casefold", 1, _casefold, deterministic=True)


def make_engine(url: str) -> Engine:
    """Create an engine; SQLite URLs get thread-safe settings and pragmas.

    In-memory SQLite uses a single shared connection so every session sees the
    same database (used by the test suite). Bound parameters are hidden from
    error messages so database errors never log personal data.
    """
    kwargs: dict = {"hide_parameters": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if url in _IN_MEMORY_URLS:
            kwargs["poolclass"] = StaticPool
    engine = create_engine(url, **kwargs)
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", _apply_sqlite_pragmas)
    return engine


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Return a session factory whose objects stay readable after commit."""
    return sessionmaker(engine, expire_on_commit=False)
