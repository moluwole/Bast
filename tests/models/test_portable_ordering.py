"""Portable ordering, keyset cursors and `contains`: identical results on every supported database.

Nulls sort last in both directions (native `NULLS LAST` where the database has it, a null-rank
`CASE` key on MySQL, MariaDB and SQL Server), cursors page through exactly what `get()` returns,
and `contains` is a case-insensitive substring match with `%` and `_` taken literally.

The database-backed tests run on whatever `TEST_DATABASE_URL` names (SQLite by default)."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import ColumnElement, Integer, column, select, table
from sqlalchemy.dialects import mssql, mysql, oracle, postgresql, sqlite
from sqlalchemy.engine import Dialect

from bast._context import context, system
from bast.database import Database
from bast.database.dialect import dialect_name, like_contains, nulls_last
from bast.organizations import Organization
from tests.support.shop_models import Customer

SYSTEM = system("test")

_things = table("things", column("nickname"), column("id"), column("score", Integer))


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
        assert "CASE WHEN (THINGS.NICKNAME IS NULL) THEN 1 ELSE 0 END" in sql  # literals, not parameters
        assert sql.endswith(f"THINGS.NICKNAME {direction}")


def test_nulls_last_on_a_bare_column_sorts_ascending() -> None:
    assert "NICKNAME NULLS LAST" in _sql(postgresql.dialect(), *nulls_last(_things.c.nickname, "postgresql"))
    assert _sql(mysql.dialect(), *nulls_last(_things.c.nickname, "mysql")).endswith("THINGS.NICKNAME")


def test_nulls_last_unwraps_only_a_direction() -> None:
    """Another unary expression (here a negation) is the sort value itself: its null test keeps it."""
    sql = _sql(mysql.dialect(), *nulls_last(-_things.c.score, "mysql"))
    assert "CASE WHEN (-THINGS.SCORE IS NULL) THEN 1 ELSE 0 END" in sql
    sql = _sql(mysql.dialect(), *nulls_last((-_things.c.score).desc(), "mysql"))
    assert "CASE WHEN (-THINGS.SCORE IS NULL) THEN 1 ELSE 0 END" in sql


def test_unknown_dialect_gets_the_portable_case_form() -> None:
    assert len(nulls_last(_things.c.nickname, "somedb")) == 2


def test_contains_compiles_to_case_insensitive_like_with_escape() -> None:
    query = Customer.where(name__contains="a%b")
    (condition,) = query._conditions  # pyright: ignore[reportPrivateUsage]
    assert isinstance(condition, ColumnElement)
    for dialect in (mysql.dialect(), mysql.dialect(is_mariadb=True), mssql.dialect(), sqlite.dialect()):
        sql = str(condition.compile(dialect=dialect)).upper()
        assert "LOWER(" in sql and " LIKE " in sql and "ESCAPE '/'" in sql
        assert "BINARY" not in sql
    sql = str(condition.compile(dialect=postgresql.dialect())).upper()
    assert " ILIKE " in sql and "ESCAPE '/'" in sql


def _bound_pattern(condition: Any, dialect: Any) -> str:
    """The LIKE pattern `condition` sends to `dialect`'s driver (after the bind parameter's own processing)."""
    compiled = condition.compile(dialect=dialect)
    for name, value in compiled.params.items():
        if isinstance(value, str):
            processor = compiled.binds[name].type.bind_processor(dialect)
            return processor(value) if processor is not None else value
    raise AssertionError("no string parameter")


def test_contains_escapes_the_bracket_only_on_sql_server() -> None:
    """`[` opens a character class in SQL Server's LIKE: there the pattern carries it escaped. Nowhere else
    is it special, so it is left as it is (Cody M-1)."""
    (condition,) = Customer.where(name__contains="[a]%")._conditions  # pyright: ignore[reportPrivateUsage]
    assert isinstance(condition, ColumnElement)
    assert _bound_pattern(condition, mssql.dialect()) == "%/[a]/%%"
    for dialect in (postgresql.dialect(), mysql.dialect(), mysql.dialect(is_mariadb=True), sqlite.dialect()):
        assert _bound_pattern(condition, dialect) == "%[a]/%%", dialect.name
    assert like_contains("[a]_/", "mssql") == "%/[a]/_//%"
    assert like_contains("[a]_/", "postgresql") == "%[a]/_//%"


# --- dialect name from the live session ----------------------------------------------------------


async def test_dialect_name_comes_from_the_session(database: Database) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        assert dialect_name(ctx.session) == database.engine.dialect.name


# --- behaviour on the live database --------------------------------------------------------------


def _expected_order(rows: list[dict[str, Any]], order: tuple[str, ...]) -> list[int]:
    """Ids in `order` (nulls last in either direction), `id` ascending as the final tie-breaker."""
    ranked = sorted(rows, key=lambda row: row["id"])
    for spec in reversed(order):  # stable sorts, least significant key first
        name, descending = spec.lstrip("-"), spec.startswith("-")
        present = sorted((r for r in ranked if r[name] is not None), key=lambda r: r[name], reverse=descending)
        ranked = present + [r for r in ranked if r[name] is None]
    return [row["id"] for row in ranked]


ORDERINGS: list[tuple[str, ...]] = [("nickname",), ("-nickname",), ("-nickname", "name"), ("nickname", "-name")]


@pytest.mark.parametrize("order", ORDERINGS, ids=lambda order: ",".join(order))
async def test_cursor_pages_through_nulls_identically(database: Database, order: tuple[str, ...]) -> None:
    org = await _org()
    nicknames: list[str | None] = ["b", None, "a", None, "c", "a", None]
    names = ["m", "z", "a", "m", "q", "z", "a"]
    ids = await _customers(org, names, nicknames)
    rows = [{"id": i, "name": n, "nickname": k} for i, n, k in zip(ids, names, nicknames, strict=True)]
    expected = _expected_order(rows, order)

    async with context(actor=SYSTEM, org=org):
        assert [c.id for c in await Customer.query().order_by(*order).get()] == expected
        for size in (1, 2, 3):
            assert await _page_through(order, size) == expected, f"page size {size}"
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



async def test_contains_treats_brackets_literally(database: Database) -> None:
    org = await _org()
    await _customers(org, ["x[a]y", "xay", "x[]y"])
    async with context(actor=SYSTEM, org=org):
        assert [c.name for c in await Customer.where(name__contains="[a]").get()] == ["x[a]y"]
        assert [c.name for c in await Customer.where(name__contains="[]").get()] == ["x[]y"]
        assert await Customer.where(name__contains="]").count() == 2
