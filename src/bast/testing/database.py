"""A clean database for each test: which database, a guard against emptying a real one, and the tables.

    url = test_database_url(tmp_path)        # BAST_TEST_DATABASE_URL, TEST_DATABASE_URL, else SQLite in tmp_path
    check_safe_to_empty(url)                 # a server database or SQLite file must have `test` in its name
    await create_tables(engine)              # once
    await empty_tables(engine)               # after each test: no rows, ids start again at 1
    await drop_tables(engine)                # at the end

`DriverSuite` (`bast.testing.search`) reaches the database through the helpers below too: `table_names`,
`drop_tables(engine, tables=...)`, `database_name`, `wait_for_full_text`, `full_text_installed`,
`keep_configured_database` and `release_configured_database`.

The tables are those of `bast.models.registry.metadata` as it is configured: building the app
(`Bast(...)`) configures it for the app's features, so build the app first.

Under pytest-xdist, `worker_database_url(url, worker)` gives each worker its own database on
Postgres, MySQL, MariaDB and SQL Server (the pytest plugin does it itself).

SQLAlchemy and pytest are imported when a function needs them, so importing this module costs nothing.
"""

import asyncio
import contextlib
import os
import re
from collections.abc import Generator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from bast._dialects import MYSQL_FAMILY

if TYPE_CHECKING:
    from sqlalchemy import Table
    from sqlalchemy.engine import URL, Connection
    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

__all__ = [
    "check_safe_to_empty",
    "create_tables",
    "database_name",
    "drop_tables",
    "empty_tables",
    "full_text_installed",
    "keep_configured_database",
    "release_configured_database",
    "table_names",
    "test_database_url",
    "wait_for_full_text",
    "worker_database_url",
]

URL_VARIABLES: Final = ("BAST_TEST_DATABASE_URL", "TEST_DATABASE_URL")
"""Where the test database URL is read from, first match wins; SQLite under `tmp_path` without either."""

ALLOW_ANY_DATABASE: Final = "BAST_TEST_ALLOW_ANY_DATABASE"
"""Set to "1" to let the tests empty a server database whose name has no `test` in it."""

_TEST_WORD: Final = re.compile(r"(?:^|(?<=[_.\-0-9]))(?:testing|tests|test)(?=$|[_.\-0-9])", re.IGNORECASE)
"""`test`, `tests` or `testing` as a word of a database name."""

_UNREADABLE_URL: Final = "The test database URL could not be read as a SQLAlchemy URL (not shown: it may hold a password)"


def test_database_url(tmp_path: Path) -> str:
    """The database the tests run on: `BAST_TEST_DATABASE_URL`, then `TEST_DATABASE_URL`, then a
    SQLite file under `tmp_path`. An empty variable counts as unset."""
    for name in URL_VARIABLES:
        if url := os.environ.get(name):
            return url
    return f"sqlite+aiosqlite:///{tmp_path}/test.db"


test_database_url.__test__ = False  # pyright: ignore[reportFunctionMemberAccess]  # not a test, whatever its name


def check_safe_to_empty(url: str, *, allowed_root: Path | None = None) -> None:
    """Raise RuntimeError unless the tests may empty the database `url` names.

    A server database may be emptied only when its name has the word `test`, `tests` or `testing` in
    it (any case): the whole name, or bounded by its start or end, `_`, `-`, `.` or a digit, so
    `bast_test`, `test_app` and `app-tests-2` pass and `latest` or `contest` do not. Or when
    `BAST_TEST_ALLOW_ANY_DATABASE=1`. This is what stops a leaked `DATABASE_URL` from wiping a real
    database.

    A URL whose query carries `database`, `db`, `dbname` or `odbc_connect` is refused too: drivers let
    those override the database the URL names (SQL Server's `odbc_connect` ignores the host and path
    altogether), so the name checked would not be the one connected to.

    A SQLite database passes when it is in memory, when its file lies under `allowed_root` (the plugin
    passes pytest's base temporary directory), or when the file's name has the word `test` in it by the
    same rule as above (`test.db`, `app_test.sqlite`); any other file is refused. The error names the
    database, never the URL or its password. `empty_tables` and `drop_tables` check it themselves (they
    take the same `allowed_root`)."""
    _check_safe(_parse(url), allowed_root)


_URL_DATABASE_KEYS: Final = ("database", "db", "dbname", "odbc_connect")
"""URL query keys that some drivers read as the database to connect to, whatever the URL's path says."""


def _check_safe(parsed: "URL", allowed_root: Path | None = None) -> None:
    if os.environ.get(ALLOW_ANY_DATABASE) == "1":
        return
    backend = parsed.get_backend_name()
    if backend == "sqlite":
        _check_safe_sqlite(parsed, allowed_root)
        return
    for key in parsed.query:
        if key.lower() in _URL_DATABASE_KEYS:
            raise RuntimeError(
                f"Refusing to empty the {backend} database: the test database URL has the query option {key!r}, "
                "which the driver reads as the database to connect to, so the database the URL names is not "
                f"the one the tests would empty. Put the database in the URL's path, or set {ALLOW_ANY_DATABASE}=1."
            )
    name = parsed.database or ""
    if _TEST_WORD.search(name):
        return
    shown = repr(name) if name else "with no name"
    raise RuntimeError(
        f"Refusing to empty the {parsed.get_backend_name()} database {shown}: its name does not have test, tests or "
        "testing in it as a word (the whole name, or next to _, -, . or a digit), so it may be a real database. "
        f"Point BAST_TEST_DATABASE_URL at a test database, or set {ALLOW_ANY_DATABASE}=1."
    )


def _check_safe_sqlite(parsed: "URL", allowed_root: Path | None) -> None:
    name = parsed.database or ""
    if name in ("", ":memory:", "file::memory:"):
        return
    path = Path(name).resolve()
    if allowed_root is not None and path.is_relative_to(allowed_root.resolve()):
        return
    if _TEST_WORD.search(path.name):
        return
    raise RuntimeError(
        f"Refusing to empty the SQLite file {path.name!r}: it is not in memory, not under pytest's temporary "
        "directory and its name does not have test, tests or testing in it as a word, so it may be a real "
        f"database. Use a file named like test.db, or set {ALLOW_ANY_DATABASE}=1."
    )


async def create_tables(engine: "AsyncEngine") -> None:
    """Create every table of the configured model registry (those that exist already are kept)."""
    from bast.models import registry

    async with engine.begin() as conn:
        await conn.run_sync(registry.metadata.create_all)


async def drop_tables(
    engine: "AsyncEngine", *, allowed_root: Path | None = None, tables: "Sequence[Table] | None" = None
) -> None:
    """Drop every table of the configured model registry (only `tables`, when given), once the guard
    (`check_safe_to_empty`, with `allowed_root`) allows it."""
    from bast.models import registry

    _check_safe(engine.url, allowed_root)
    if tables is not None and not tables:
        return
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: registry.metadata.drop_all(sync, tables=tables))


async def table_names(engine: "AsyncEngine") -> set[str]:
    """The names of the tables in the database `engine` connects to."""
    from sqlalchemy import inspect

    async with engine.connect() as conn:
        return set(await conn.run_sync(lambda sync: inspect(sync).get_table_names()))


def database_name(url: str) -> str:
    """The name of the database `url` names (empty when it names none); RuntimeError, without the URL, when
    it cannot be read."""
    return _parse(url).database or ""


async def empty_tables(engine: "AsyncEngine", *, allowed_root: Path | None = None) -> None:
    """Delete every row of every table of the configured model registry, and start ids again at 1, once
    the guard (`check_safe_to_empty`, with `allowed_root`) allows it.

    - Postgres: one `TRUNCATE ... RESTART IDENTITY CASCADE`.
    - MySQL and MariaDB: `DELETE` and `AUTO_INCREMENT = 1` per table, foreign key checks off meanwhile.
    - SQL Server: `DELETE`, children first, then `DBCC CHECKIDENT (..., RESEED, 0)` for each identity
      that has been used (reseeding an unused one would make the next id 0).
    - SQLite: `DELETE`, children first, and `sqlite_sequence` when it exists.

    An append-only table (`bast.AppendOnly`, the change log's too) refuses `DELETE` by trigger: MySQL and MariaDB
    `TRUNCATE` it, which no row trigger stops; SQL Server disables its triggers around the `DELETE` (it refuses to
    truncate a table a foreign key references); and SQLite drops its triggers, deletes, then creates them again."""
    from bast.models import registry

    _check_safe(engine.url, allowed_root)
    tables = list(reversed(registry.metadata.sorted_tables))  # children before parents
    if not tables:
        return
    backend = engine.dialect.name
    if backend in MYSQL_FAMILY:
        async with engine.connect() as conn:
            await conn.run_sync(_empty_mysql, tables)
        return
    async with engine.begin() as conn:
        await conn.run_sync(_empty, tables)


def _empty(conn: "Connection", tables: "list[Table]") -> None:
    from sqlalchemy import text

    from bast.models.append_only import guards_of

    backend = conn.dialect.name
    preparer = conn.dialect.identifier_preparer
    names = [preparer.format_table(table) for table in tables]
    if backend == "postgresql":
        conn.execute(text(f"TRUNCATE {', '.join(names)} RESTART IDENTITY CASCADE"))
        return
    for table, name in zip(tables, names, strict=True):
        guards = guards_of(table)
        if guards and backend == "mssql":
            listed = ", ".join(preparer.quote(trigger.name) for trigger in guards)
            conn.exec_driver_sql(f"ALTER TABLE {name} DISABLE TRIGGER {listed}")
            conn.exec_driver_sql(f"DELETE FROM {name}")
            conn.exec_driver_sql(f"ALTER TABLE {name} ENABLE TRIGGER {listed}")
        elif guards and backend == "sqlite":
            _delete_around_triggers(conn, table, name)
        else:
            conn.execute(text(f"DELETE FROM {name}"))
    if backend == "mssql":
        for table, name in zip(tables, names, strict=True):
            if table.autoincrement_column is None:
                continue
            literal = name.replace("'", "''")
            conn.execute(
                text(
                    "IF EXISTS (SELECT 1 FROM sys.identity_columns "
                    f"WHERE object_id = OBJECT_ID(N'{literal}') AND last_value IS NOT NULL) "
                    f"DBCC CHECKIDENT (N'{literal}', RESEED, 0) WITH NO_INFOMSGS"
                )
            )
    elif backend == "sqlite":
        if conn.execute(text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'")).first():
            conn.execute(text("DELETE FROM sqlite_sequence"))


def _delete_around_triggers(conn: "Connection", table: "Table", name: str) -> None:
    """SQLite: empty an append-only table with its triggers dropped, then create them again, in the same
    transaction, from the SQL the database holds for them."""
    from sqlalchemy import text

    rows = conn.execute(
        text("SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = :table"), {"table": table.name}
    ).all()
    for trigger, _sql in rows:
        conn.exec_driver_sql(f"DROP TRIGGER {conn.dialect.identifier_preparer.quote(trigger)}")
    conn.exec_driver_sql(f"DELETE FROM {name}")
    for _trigger, sql in rows:
        conn.exec_driver_sql(sql)


def _empty_mysql(conn: "Connection", tables: "list[Table]") -> None:
    """MySQL and MariaDB: `ALTER TABLE` commits as it goes, so the session's foreign key checks are
    turned off around the whole run, and on again before the connection goes back to the pool.

    On a failure nothing more is sent: the connection (which may still have the checks off, or be
    dead) is invalidated so the pool never hands it out again, and the original error is raised."""
    from sqlalchemy import text

    from bast.models.append_only import guards_of

    preparer = conn.dialect.identifier_preparer
    try:
        conn.execute(text("SET FOREIGN_KEY_CHECKS = 0"))
        for table in tables:
            name = preparer.format_table(table)
            if guards_of(table):
                conn.execute(text(f"TRUNCATE TABLE {name}"))  # resets AUTO_INCREMENT; no row trigger fires
                continue
            conn.execute(text(f"DELETE FROM {name}"))
            conn.execute(text(f"ALTER TABLE {name} AUTO_INCREMENT = 1"))
        conn.execute(text("SET FOREIGN_KEY_CHECKS = 1"))
        conn.commit()
    except BaseException:
        with contextlib.suppress(Exception):
            conn.invalidate()
        raise


def worker_database_url(url: str, worker: str) -> str:
    """`url` with its own database for pytest-xdist worker `worker` (`gw0`, `gw1`, ...; empty when not
    under xdist, and then `url` itself).

    - Postgres: the database `<name>_<worker>` on the same server, created when missing.
    - MySQL and MariaDB: the same, with `CREATE DATABASE IF NOT EXISTS`; the account needs the
      CREATE privilege, or a pytest.UsageError says so.
    - SQL Server: the same, created from `master` with read committed snapshot isolation on (Bast
      refuses SQL Server without it); the login needs CREATE DATABASE, or a pytest.UsageError says so.
    - SQLite and anything else: `url` (a SQLite file is per test already).

    The worker databases are kept between runs (a local server collects `<name>_gw0`, `_gw1`, ...)."""
    if not worker:
        return url
    import pytest

    base = _parse(url)
    backend = base.get_backend_name()
    if backend not in ("postgresql", "mssql") and backend not in MYSQL_FAMILY:
        return url
    if not base.database:
        raise pytest.UsageError("The test database URL must name a database to run under pytest -n")
    name = f"{base.database}_{worker}"
    if backend == "postgresql":
        _create_postgres_database(base, name)
    elif backend == "mssql":
        _create_mssql_database(base, name)
    else:
        _create_mysql_database(base, name)
    return base.set(database=name).render_as_string(hide_password=False)


def _create_postgres_database(base: "URL", name: str) -> None:
    """Create `name` from the `postgres` maintenance database, so the URL's own database need not exist.

    The URL's query holds SQLAlchemy dialect options (prepared_statement_cache_size, ...) that asyncpg
    would send to the server as settings: connect with the server address and credentials only."""
    import asyncio

    admin = base.set(drivername="postgresql", database="postgres", query={}).render_as_string(hide_password=False)
    ssl = base.query.get("ssl")

    async def create() -> None:
        import asyncpg  # pyright: ignore[reportMissingTypeStubs]

        driver: Any = asyncpg  # untyped
        conn: Any = await driver.connect(admin, ssl=ssl)
        try:
            if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name):
                quoted = name.replace('"', '""')
                try:
                    await conn.execute(f'CREATE DATABASE "{quoted}"')
                except driver.DuplicateDatabaseError:
                    pass  # created by another process since the check
        finally:
            await conn.close()

    asyncio.run(create())


def _create_mysql_database(base: "URL", name: str) -> None:
    """Create `name` on the MySQL or MariaDB server `base` names, connecting without a database."""
    import asyncio

    import pytest
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from bast.database.engine import create_engine

    async def create() -> str | None:
        engine = create_engine(base.set(database=None))
        try:
            quoted = engine.dialect.identifier_preparer.quote_identifier(name)
            async with engine.connect() as conn:
                await conn.execute(text(f"CREATE DATABASE IF NOT EXISTS {quoted}"))
        except DBAPIError as exc:
            return str(exc.orig)
        finally:
            await engine.dispose()
        return None

    failure = asyncio.run(create())
    if failure is not None:
        raise pytest.UsageError(
            f"Could not create the test database {name!r} for this xdist worker ({failure}). Give the account "
            "the CREATE privilege, create the database yourself, or run the tests without pytest -n."
        )


def _create_mssql_database(base: "URL", name: str) -> None:
    """Create `name` on the SQL Server `base` names, from `master` and outside a transaction (SQL Server runs
    neither statement inside one), and turn read committed snapshot isolation on for it.

    Both statements are no-ops on a database kept from an earlier run that has it on already. Another
    process creating the same database meanwhile is fine: its "already exists" (error 1801) is ignored."""
    import asyncio

    import pytest
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from bast.database.engine import create_engine

    literal = name.replace("'", "''")

    async def create() -> str | None:
        engine = create_engine(base.set(database="master")).execution_options(isolation_level="AUTOCOMMIT")
        try:
            quoted = engine.dialect.identifier_preparer.quote_identifier(name)
            async with engine.connect() as conn:
                try:
                    await conn.execute(text(f"IF DB_ID(N'{literal}') IS NULL CREATE DATABASE {quoted}"))
                except DBAPIError as exc:
                    if "1801" not in str(exc.orig):  # created by another process since the check
                        raise
                await conn.execute(
                    text(
                        "IF EXISTS (SELECT 1 FROM sys.databases WHERE name = N'"
                        f"{literal}' AND is_read_committed_snapshot_on = 0) "
                        f"ALTER DATABASE {quoted} SET READ_COMMITTED_SNAPSHOT ON WITH ROLLBACK IMMEDIATE"
                    )
                )
        except DBAPIError as exc:
            return str(exc.orig)
        finally:
            await engine.dispose()
        return None

    failure = asyncio.run(create())
    if failure is not None:
        raise pytest.UsageError(
            f"Could not create the test database {name!r} for this xdist worker ({failure}). Give the login "
            "the CREATE DATABASE permission, create the database yourself (with READ_COMMITTED_SNAPSHOT ON), "
            "or run the tests without pytest -n."
        )


def _parse(url: str) -> "URL":
    """`url` parsed; RuntimeError (without the URL, which may hold a password) when it cannot be."""
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError

    parsed: URL | None = None
    try:
        parsed = make_url(url)
    except (ArgumentError, ValueError):
        pass
    if parsed is None:  # raised outside the `except`, so the exception has no __context__ (the URL text)
        raise RuntimeError(_UNREADABLE_URL)
    return parsed


FULL_TEXT_TIMEOUT: Final = 30.0
"""How long `wait_for_full_text` waits, in seconds. A fresh full-text index usually fills in under a second, but on a
busy CI runner SQL Server 2017 once took more than 10."""


async def wait_for_full_text(session: "AsyncSession | AsyncConnection") -> None:
    """On SQL Server, wait until its full-text index has taken in the committed rows (it fills in the
    background, a short while after the commit); on every other database, and on SQL Server without the search
    feature's full-text catalog (search off, or on the memory backend), return at once.

    Raises `AssertionError` when the index is still filling after `FULL_TEXT_TIMEOUT` seconds."""
    from sqlalchemy import text

    from bast.database.dialect import dialect_name

    if dialect_name(session) != "mssql":
        return
    for _ in range(int(FULL_TEXT_TIMEOUT / 0.1)):
        await asyncio.sleep(0.1)  # change tracking starts after the commit: idle (0) right away is not yet "done"
        status = await session.scalar(text("SELECT FULLTEXTCATALOGPROPERTY('bast_search', 'PopulateStatus')"))
        if status is None or status == 0:  # NULL: there is no catalog, so nothing fills
            return
    raise AssertionError(f"SQL Server's full-text index was not filled within {FULL_TEXT_TIMEOUT:g} seconds")


async def full_text_installed(engine: "AsyncEngine") -> bool:
    """Whether SQL Server's Full-Text Search component is installed on the server `engine` connects to."""
    from sqlalchemy import text

    async with engine.connect() as conn:
        return await conn.scalar(text("SELECT FULLTEXTSERVICEPROPERTY('IsFullTextInstalled')")) == 1


@contextlib.contextmanager
def keep_configured_database() -> Generator[None]:
    """The database Bast has configured (`bast.database.get_database()`) put back as it was afterwards, whatever
    was configured inside."""
    from bast.database import engine as bast_db

    saved = bast_db._database  # pyright: ignore[reportPrivateUsage]
    try:
        yield
    finally:
        bast_db._database = saved  # pyright: ignore[reportPrivateUsage]


async def release_configured_database() -> None:
    """Dispose of the database Bast has configured, if any, and forget it."""
    from bast.database import engine as bast_db
    from bast.errors import ConfigurationError

    try:
        database = bast_db.get_database()
    except ConfigurationError:
        return
    try:
        await database.engine.dispose()
    finally:
        bast_db.reset()
