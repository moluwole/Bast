"""Portable ordering, keyset cursors and `contains`: identical results on every supported database.

Nulls sort last in both directions (native `NULLS LAST` where the database has it, a null-rank
`CASE` key on MySQL, MariaDB and SQL Server), cursors page through exactly what `get()` returns,
and `contains` is a case-insensitive substring match with `%` and `_` taken literally.

The database-backed tests run on whatever `TEST_DATABASE_URL` names (SQLite by default)."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import column, select, table
from sqlalchemy.dialects import mssql, mysql, oracle, postgresql, sqlite
from sqlalchemy.engine import Dialect

from bast._context import context, system
from bast.database import Database
from bast.database.dialect import dialect_name, nulls_last
from bast.organizations import Organization
from tests.support.shop_models import Customer

SYSTEM = system("test")

_things = table("things", column("nickname"), column("id"))


def _sql(dialect: Dialect, *order: object) -> str:
    statement = select(_things.c.id).order_by(*order)  # pyright: ignore[reportArgumentType]
    return str(statement.compile(dialect=dialect)).upper()


async def _org() -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="One", slug="one")
        await org.save()
        return org.id


async def _customers(org_id: int, names: list[str], nicknames: list[str | None] | None = None) -> list[int]:
    ids: list[int] = []
    async with context(actor=SYSTEM, org=org_id):
        for n, name in enumerate(names):
            nickname = nicknames[n] if nicknames is not None else None
            customer = Customer(name=name, email=f"c{n}@example.com", nickname=nickname)
            await customer.save()
            ids.append(customer.id)
    return ids


async def _page_through(query_order: tuple[str, ...], size: int) -> list[int]:
    seen: list[int] = []
    cursor: str | None = None
    while True:
        page = await Customer.query().order_by(*query_order).paginate(first=size, after=cursor)
        seen.extend(c.id for c in page.items)
        cursor = page.next_cursor
        if cursor is None:
            return seen


# --- compiled SQL --------------------------------------------------------------------------------


@pytest.mark.parametrize("dialect", [postgresql.dialect(), sqlite.dialect(), oracle.dialect()])
def test_postgres_keeps_native_nulls_last(dialect: Dialect) -> None:
    keys = nulls_last(_things.c.nickname.desc(), dialect.name)
    assert len(keys) == 1
    sql = _sql(dialect, *keys)
    assert "NICKNAME DESC NULLS LAST" in sql
    assert "CASE" not in sql


@pytest.mark.parametrize("dialect", [mysql.dialect(), mysql.dialect(is_mariadb=True), mssql.dialect()])
def test_mysql_and_mssql_use_case_ordering(dialect: Dialect) -> None:
    for clause, direction in ((_things.c.nickname.asc(), "ASC"), (_things.c.nickname.desc(), "DESC")):
        keys = nulls_last(clause, dialect.name)
        assert len(keys) == 2
        sql = _sql(dialect, *keys)
        assert "NULLS" not in sql
        assert "CASE WHEN (THINGS.NICKNAME IS NULL) THEN" in sql
        assert sql.endswith(f"THINGS.NICKNAME {direction}")


def test_nulls_last_on_a_bare_column_sorts_ascending() -> None:
    assert "NICKNAME NULLS LAST" in _sql(postgresql.dialect(), *nulls_last(_things.c.nickname, "postgresql"))
    assert _sql(mysql.dialect(), *nulls_last(_things.c.nickname, "mysql")).endswith("THINGS.NICKNAME")


def test_unknown_dialect_gets_the_portable_case_form() -> None:
    assert len(nulls_last(_things.c.nickname, "somedb")) == 2


def test_contains_compiles_to_case_insensitive_like_with_escape() -> None:
    query = Customer.where(name__contains="a%b")
    (condition,) = query._conditions  # pyright: ignore[reportPrivateUsage]
    for dialect in (mysql.dialect(), mysql.dialect(is_mariadb=True), mssql.dialect(), sqlite.dialect()):
        sql = str(condition.compile(dialect=dialect)).upper()
        assert "LOWER(" in sql and " LIKE " in sql and "ESCAPE '/'" in sql
        assert "BINARY" not in sql
    sql = str(condition.compile(dialect=postgresql.dialect())).upper()
    assert " ILIKE " in sql and "ESCAPE '/'" in sql


# --- dialect name from the live session ----------------------------------------------------------


async def test_dialect_name_comes_from_the_session(database: Database) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        assert dialect_name(ctx.session) == database.engine.dialect.name


# --- behaviour on the live database --------------------------------------------------------------


@pytest.mark.parametrize("descending", [False, True])
async def test_cursor_pages_through_nulls_identically(database: Database, descending: bool) -> None:
    org = await _org()
    nicknames: list[str | None] = ["b", None, "a", None, "c", "a", None]
    ids = await _customers(org, [f"C{n}" for n in range(7)], nicknames)
    by_nick = dict(zip(ids, nicknames, strict=True))
    non_null = [i for i in ids if by_nick[i] is not None]
    # Values in the requested direction, id ascending as the tie-breaker, nulls last either way.
    non_null.sort(key=lambda i: by_nick[i] or "")
    if descending:
        groups: dict[str, list[int]] = {}
        for i in non_null:
            groups.setdefault(by_nick[i] or "", []).append(i)
        non_null = [i for value in sorted(groups, reverse=True) for i in sorted(groups[value])]
    expected = non_null + sorted(i for i in ids if by_nick[i] is None)
    order = ("-nickname",) if descending else ("nickname",)

    async with context(actor=SYSTEM, org=org):
        assert [c.id for c in await Customer.query().order_by(*order).get()] == expected
        assert await _page_through(order, 2) == expected
        assert await Customer.query().order_by(*order).limit(3).count() == 3


async def test_cursor_by_created_at_same_second(database: Database) -> None:
    org = await _org()
    base = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
    offsets = [500, 10, 999_999, 10, 0, 250_000]  # microseconds within one second, with a tie
    ids: list[int] = []
    async with context(actor=SYSTEM, org=org):
        for n, micro in enumerate(offsets):
            customer = Customer(name=f"T{n}", email=f"t{n}@example.com")
            customer.created_at = base + timedelta(microseconds=micro)
            await customer.save()
            ids.append(customer.id)
    by_time = sorted(zip(offsets, ids, strict=True))
    ascending = [i for _, i in by_time]
    descending = [i for _, i in sorted(by_time, key=lambda pair: (-pair[0], pair[1]))]

    async with context(actor=SYSTEM, org=org):
        assert await _page_through(("created_at",), 2) == ascending
        assert await _page_through(("-created_at",), 2) == descending
        assert await _page_through(("-created_at",), 1) == descending


async def test_contains_is_case_insensitive_everywhere(database: Database) -> None:
    org = await _org()
    await _customers(org, ["Ada Lovelace", "ADAM", "grace", "Madam"])
    async with context(actor=SYSTEM, org=org):
        assert await Customer.where(name__contains="ada").count() == 3
        assert await Customer.where(name__contains="ADA").count() == 3
        assert await Customer.where(name__contains="Grace").count() == 1
        assert await Customer.where(name__contains="xyz").count() == 0


async def test_contains_escapes_wildcards(database: Database) -> None:
    org = await _org()
    await _customers(org, ["100% sure", "1000 sure", "a_b", "axb", "back/slash", "back\\slash"])
    async with context(actor=SYSTEM, org=org):
        assert [c.name for c in await Customer.where(name__contains="0%").get()] == ["100% sure"]
        assert [c.name for c in await Customer.where(name__contains="a_b").get()] == ["a_b"]
        assert [c.name for c in await Customer.where(name__contains="k/s").get()] == ["back/slash"]
        assert [c.name for c in await Customer.where(name__contains="k\\s").get()] == ["back\\slash"]
        assert await Customer.where(name__contains="%").count() == 1
        assert await Customer.where(name__contains="_").count() == 1

