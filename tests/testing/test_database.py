"""A clean database for each test: the URL, the guard, and creating, emptying and dropping tables.

The table tests run on whichever database `TEST_DATABASE_URL` names (SQLite in `tmp_path` without
one); CI runs them on all four."""

import asyncio
import contextlib
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Table, event, func, insert, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from bast.database.engine import create_engine
from bast.testing.database import (
    check_safe_to_empty,
    create_tables,
    drop_tables,
    empty_tables,
    test_database_url,
    worker_database_url,
)
from tests.support.shop_models import Country, Customer, Order

REPO = Path(__file__).resolve().parents[2]
URL_VARIABLES = ("BAST_TEST_DATABASE_URL", "TEST_DATABASE_URL")


def test_url_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*URL_VARIABLES, "BAST_TEST_ALLOW_ANY_DATABASE"):
        monkeypatch.delenv(name, raising=False)
    assert test_database_url(tmp_path) == f"sqlite+aiosqlite:///{tmp_path}/test.db"
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql+asyncpg://u@h/ci_test")
    assert test_database_url(tmp_path) == "postgresql+asyncpg://u@h/ci_test"
    monkeypatch.setenv("BAST_TEST_DATABASE_URL", "postgresql+asyncpg://u@h/app_test")
    assert test_database_url(tmp_path) == "postgresql+asyncpg://u@h/app_test"
    monkeypatch.setenv("BAST_TEST_DATABASE_URL", "")  # empty is unset
    assert test_database_url(tmp_path) == "postgresql+asyncpg://u@h/ci_test"


def test_guard_refuses_non_test_database_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BAST_TEST_ALLOW_ANY_DATABASE", raising=False)
    with pytest.raises(RuntimeError, match="production") as refused:
        check_safe_to_empty("postgresql+asyncpg://u:s3cret-pw@h/production")
    assert "s3cret-pw" not in str(refused.value)
    assert refused.value.__cause__ is None and refused.value.__context__ is None
    for url in ("mysql+asyncmy://u@h/app", "mssql+aioodbc://u@h/", "postgresql+asyncpg://u@h"):
        with pytest.raises(RuntimeError):
            check_safe_to_empty(url)  # no database name is no test database either
    check_safe_to_empty("postgresql+asyncpg://u:pw@h/bast_test")
    check_safe_to_empty("mysql+asyncmy://u:pw@h/test_shop?charset=utf8mb4")
    check_safe_to_empty("mssql+aioodbc://u:pw@h/Shop_Test?driver=ODBC+Driver+18+for+SQL+Server")
    monkeypatch.setenv("BAST_TEST_ALLOW_ANY_DATABASE", "true")  # only "1" allows it
    with pytest.raises(RuntimeError):
        check_safe_to_empty("postgresql+asyncpg://u@h/production")
    monkeypatch.setenv("BAST_TEST_ALLOW_ANY_DATABASE", "1")
    check_safe_to_empty("postgresql+asyncpg://u@h/production")


@pytest.mark.parametrize("name", ["bast_test", "test_app", "app-tests-2", "testing", "TEST", "shop.test", "test2", "Shop_Testing"])
def test_guard_accepts_test_as_a_word(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BAST_TEST_ALLOW_ANY_DATABASE", raising=False)
    check_safe_to_empty(f"postgresql+asyncpg://u@h/{name}")


@pytest.mark.parametrize("name", ["latest", "contest", "attestations", "production", "testy", "pretest"])
def test_guard_refuses_test_inside_another_word(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BAST_TEST_ALLOW_ANY_DATABASE", raising=False)
    with pytest.raises(RuntimeError, match="test, tests or testing"):
        check_safe_to_empty(f"postgresql+asyncpg://u@h/{name}")


@pytest.mark.parametrize("operation", [empty_tables, drop_tables])
async def test_destructive_operations_check_the_guard_before_connecting(
    operation: Callable[[AsyncEngine], Awaitable[None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BAST_TEST_ALLOW_ANY_DATABASE", raising=False)
    production = create_async_engine("postgresql+asyncpg://u:s3cret-pw@unreachable.invalid/production")
    connected: list[object] = []
    event.listen(production.sync_engine, "connect", lambda *args: connected.append(args))  # pyright: ignore[reportUnknownLambdaType]
    try:
        with pytest.raises(RuntimeError, match="production") as refused:
            await operation(production)
    finally:
        await production.dispose()
    assert "s3cret-pw" not in str(refused.value)
    assert connected == []


class _DyingConnection:
    """A MySQL connection that fails at the first DELETE."""

    def __init__(self) -> None:
        from sqlalchemy.dialects import mysql

        self.dialect = mysql.dialect()
        self.statements: list[str] = []
        self.invalidated = False

    def execute(self, statement: Any) -> None:
        self.statements.append(str(statement))
        if str(statement).startswith("DELETE"):
            raise ConnectionError("server has gone away")

    def commit(self) -> None:
        self.statements.append("COMMIT")

    def invalidate(self) -> None:
        self.invalidated = True


def test_mysql_reset_failure_keeps_the_error_and_drops_the_connection() -> None:
    from bast.models import registry
    from bast.testing.database import _empty_mysql  # pyright: ignore[reportPrivateUsage]

    conn = _DyingConnection()
    with pytest.raises(ConnectionError, match="gone away"):
        _empty_mysql(conn, list(registry.metadata.sorted_tables))  # type: ignore[arg-type]
    assert conn.invalidated
    assert conn.statements[-1].startswith("DELETE")  # nothing more was sent on the broken connection


def test_guard_never_shows_an_unreadable_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BAST_TEST_ALLOW_ANY_DATABASE", raising=False)
    with pytest.raises(RuntimeError) as refused:
        check_safe_to_empty("not a url, password s3cret-pw")
    assert "s3cret-pw" not in str(refused.value)
    assert refused.value.__cause__ is None and refused.value.__context__ is None


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("postgresql+asyncpg://u:s3cret-pw@h/bast_test?database=production", "database"),
        ("mysql+asyncmy://u:s3cret-pw@h/bast_test?db=production", "db"),
        ("mysql+aiomysql://u:s3cret-pw@h/bast_test?DB=production", "DB"),
        ("postgresql+psycopg://u:s3cret-pw@h/bast_test?dbname=production", "dbname"),
        ("mssql+aioodbc://u:s3cret-pw@h/bast_test?odbc_connect=DRIVER%3D%7BX%7D%3BDATABASE%3Dproduction", "odbc_connect"),
        ("mssql+aioodbc://u:s3cret-pw@h/bast_test?Odbc_Connect=DATABASE%3Dproduction", "Odbc_Connect"),
    ],
)
def test_guard_refuses_a_url_query_that_overrides_the_database(
    url: str, key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BAST_TEST_ALLOW_ANY_DATABASE", raising=False)
    with pytest.raises(RuntimeError, match=key) as refused:
        check_safe_to_empty(url)
    assert "s3cret-pw" not in str(refused.value) and "production" not in str(refused.value)
    monkeypatch.setenv("BAST_TEST_ALLOW_ANY_DATABASE", "1")
    check_safe_to_empty(url)


def test_guard_sqlite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BAST_TEST_ALLOW_ANY_DATABASE", raising=False)
    check_safe_to_empty("sqlite+aiosqlite://")
    check_safe_to_empty("sqlite+aiosqlite:///:memory:")
    check_safe_to_empty("sqlite+aiosqlite:///file::memory:?cache=shared&uri=true")
    check_safe_to_empty(f"sqlite+aiosqlite:///{tmp_path}/test.db")  # a test word in the file name
    check_safe_to_empty(f"sqlite+aiosqlite:///{tmp_path}/shop_tests.sqlite")
    check_safe_to_empty(f"sqlite+aiosqlite:///{tmp_path}/app.db", allowed_root=tmp_path.parent)  # under the root
    for url in (
        f"sqlite+aiosqlite:///{tmp_path}/app.db",
        f"sqlite+aiosqlite:///{tmp_path}/latest.db",
        "sqlite+aiosqlite:///file::memory:/../app.db?uri=true",  # a real file to SQLite, not memory
    ):
        with pytest.raises(RuntimeError, match="SQLite file"):
            check_safe_to_empty(url)
    elsewhere = tmp_path / "elsewhere"
    with pytest.raises(RuntimeError, match="SQLite file"):
        check_safe_to_empty(f"sqlite+aiosqlite:///{tmp_path}/app.db", allowed_root=elsewhere)
    monkeypatch.setenv("BAST_TEST_ALLOW_ANY_DATABASE", "1")
    check_safe_to_empty(f"sqlite+aiosqlite:///{tmp_path}/app.db")


@pytest.mark.parametrize("operation", [empty_tables, drop_tables])
async def test_destructive_operations_refuse_a_sqlite_file_that_is_not_a_test_one(
    operation: Callable[[AsyncEngine], Awaitable[None]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BAST_TEST_ALLOW_ANY_DATABASE", raising=False)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/real.db")
    try:
        with pytest.raises(RuntimeError, match="SQLite file"):
            await operation(engine)
    finally:
        await engine.dispose()
    assert not (tmp_path / "real.db").exists()


def test_worker_database_url_without_a_server_database(tmp_path: Path) -> None:
    sqlite = f"sqlite+aiosqlite:///{tmp_path}/test.db"
    assert worker_database_url(sqlite, "gw0") == sqlite  # a SQLite file is per test already
    mssql = "mssql+aioodbc://sa:pw@h:1433/bast_test?driver=ODBC+Driver+18+for+SQL+Server"
    assert worker_database_url(mssql, "") == mssql  # not under xdist
    for nameless in ("postgresql+asyncpg://u@h", "mssql+aioodbc://sa:pw@h:1433?driver=ODBC+Driver+18+for+SQL+Server"):
        with pytest.raises(pytest.UsageError, match="must name a database") as refused:
            worker_database_url(nameless, "gw0")
        assert "pw@" not in str(refused.value)


def test_a_sql_server_worker_database_that_cannot_be_created_says_why_without_the_password() -> None:
    # Port 1 refuses at once: the helper must turn the driver's error into a UsageError that names the
    # database, never the URL (it holds the password).
    url = "mssql+aioodbc://sa:s3cret-pw@127.0.0.1:1/bast_test?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes"
    pytest.importorskip("pyodbc", reason="needs the mssql extra and the ODBC driver manager", exc_type=ImportError)
    with pytest.raises(pytest.UsageError, match="bast_test_gw0") as refused:
        worker_database_url(url, "gw0")
    assert "s3cret-pw" not in str(refused.value)


def test_importing_the_module_imports_no_optional_dependency() -> None:
    code = (
        "import sys, bast.testing.database\n"
        "bad = [m for m in ('sqlalchemy', 'pytest', 'asyncpg', 'asyncmy') if m in sys.modules]\n"
        "assert not bad, bad\n"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


@pytest.fixture
async def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncEngine]:
    """An engine on the test database with every registered table created; dropped afterwards."""
    monkeypatch.delenv("BAST_TEST_DATABASE_URL", raising=False)
    url = test_database_url(tmp_path)
    check_safe_to_empty(url)
    built = create_engine(url)
    try:
        await create_tables(built)
        yield built
    finally:
        await drop_tables(built)
        await built.dispose()


def table(model: type[Any]) -> Table:
    return model.__table__


def stamps() -> dict[str, datetime]:
    now = datetime.now(UTC)
    return {"created_at": now, "updated_at": now}


async def add(conn: AsyncConnection, model: type[Any], **values: Any) -> int:
    result = await conn.execute(insert(table(model)).values(**values, **stamps()))
    (new_id,) = result.inserted_primary_key or (None,)
    assert isinstance(new_id, int)
    return new_id


async def count(conn: AsyncConnection, model: type[Any]) -> int:
    return (await conn.execute(select(func.count()).select_from(table(model)))).scalar_one()


async def test_ids_restart_after_empty_tables(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await add(conn, Country, name="A", code="A")
        second = await add(conn, Country, name="B", code="B")
    assert second == 2
    await empty_tables(engine)
    async with engine.begin() as conn:
        assert await count(conn, Country) == 0
        assert await add(conn, Country, name="C", code="C") == 1


async def test_ids_start_at_one_on_a_table_never_written(engine: AsyncEngine) -> None:
    await empty_tables(engine)  # SQL Server: reseeding an unused identity would make its first id 0
    async with engine.begin() as conn:
        assert await add(conn, Country, name="A", code="A") == 1


async def test_empty_tables_handles_foreign_keys(engine: AsyncEngine) -> None:
    from bast.organizations.models import Organization

    async with engine.begin() as conn:
        org = await add(conn, Organization, name="Acme", slug="acme")
        customer = await add(conn, Customer, name="Ada", email="ada@x.test", organization_id=org)
        await add(conn, Order, customer_id=customer, total=Decimal("1.00"), status="pending", organization_id=org)
    await empty_tables(engine)
    await empty_tables(engine)  # emptying empty tables is fine too
    async with engine.begin() as conn:
        assert [await count(conn, model) for model in (Order, Customer, Organization)] == [0, 0, 0]
        org = await add(conn, Organization, name="Acme", slug="acme")
        customer = await add(conn, Customer, name="Ada", email="ada@x.test", organization_id=org)
        assert (org, customer) == (1, 1)


@pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL", "").startswith(("postgresql", "mysql", "mariadb", "mssql")),
    reason="needs a Postgres, MySQL, MariaDB or SQL Server TEST_DATABASE_URL",
)
def test_worker_database_url_creates_the_worker_database() -> None:
    # Synchronous, as in pytest_configure: it runs its own event loop.
    url = os.environ["TEST_DATABASE_URL"]
    worker_url = worker_database_url(url, "gw99")
    base = make_url(url)
    assert make_url(worker_url).database == f"{base.database}_gw99"
    assert worker_database_url(url, "gw99") == worker_url  # it exists now: no error

    async def probe() -> int:
        engine = create_engine(worker_url)
        try:
            async with engine.connect() as conn:
                return (await conn.execute(select(1))).scalar_one()
        finally:
            await engine.dispose()

    assert asyncio.run(probe()) == 1
    if base.get_backend_name() == "mssql":
        assert asyncio.run(_read_committed_snapshot(worker_url)), "Bast refuses SQL Server without RCSI"


async def _read_committed_snapshot(url: str) -> bool:
    """Whether read committed snapshot isolation is on for the SQL Server database `url` names."""
    from sqlalchemy import text

    engine = create_engine(url)
    try:
        async with engine.connect() as conn:
            query = "SELECT is_read_committed_snapshot_on FROM sys.databases WHERE name = DB_NAME()"
            return bool((await conn.execute(text(query))).scalar_one())
    finally:
        await engine.dispose()


@pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL", "").startswith("mssql"), reason="needs a SQL Server TEST_DATABASE_URL"
)
def test_worker_database_url_turns_snapshot_isolation_on_in_an_existing_sql_server_database() -> None:
    from sqlalchemy import text

    url = make_url(os.environ["TEST_DATABASE_URL"])
    name = f"{url.database}_gw98"
    master = create_engine(url.set(database="master"), isolation_level="AUTOCOMMIT")
    snapshot = text("SELECT is_read_committed_snapshot_on FROM sys.databases WHERE name = :name")

    async def snapshot_on(off: bool) -> bool:
        try:
            async with master.connect() as conn:
                if off:
                    await conn.execute(text(f"IF DB_ID(N'{name}') IS NULL CREATE DATABASE [{name}]"))
                    await conn.execute(text(f"ALTER DATABASE [{name}] SET READ_COMMITTED_SNAPSHOT OFF WITH NO_WAIT"))
                return bool((await conn.execute(snapshot, {"name": name})).scalar_one())
        finally:
            await master.dispose()

    async def drop() -> None:
        try:
            async with master.connect() as conn:
                await conn.execute(text(f"IF DB_ID(N'{name}') IS NOT NULL DROP DATABASE [{name}]"))
        finally:
            await master.dispose()

    try:
        assert not asyncio.run(snapshot_on(off=True))
        worker_database_url(url.render_as_string(hide_password=False), "gw98")
        assert asyncio.run(snapshot_on(off=False))
    finally:
        with contextlib.suppress(Exception):  # cleanup only: never hide the test's own failure
            asyncio.run(drop())  # a long-lived local server keeps no `_gw98` from it


async def test_wait_for_full_text_returns_at_once_without_a_full_text_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """On SQL Server with no `bast_search` catalog (search on the memory backend, or off), there is nothing to fill:
    FULLTEXTCATALOGPROPERTY is NULL, and waiting for it to reach 0 only timed out."""
    import bast.database.dialect
    from bast.testing.database import wait_for_full_text

    def on_mssql(session: object) -> str:
        return "mssql"

    monkeypatch.setattr(bast.database.dialect, "dialect_name", on_mssql)
    asked: list[str] = []

    class NoCatalog:
        async def scalar(self, statement: object) -> None:
            asked.append(str(statement))
            return None

    await asyncio.wait_for(wait_for_full_text(NoCatalog()), timeout=1)  # pyright: ignore[reportArgumentType]
    assert asked and "PopulateStatus" in asked[0]
