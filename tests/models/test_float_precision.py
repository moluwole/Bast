"""A `float` field keeps its exact value on every database, so a filter and a page cursor find it (17tnw2bwwgh).

MySQL and MariaDB's `FLOAT` holds 32 bits, a Python float 64. The database-backed tests run on whatever
`TEST_DATABASE_URL` names (SQLite by default)."""

import math
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import mssql, mysql, postgresql, sqlite

from bast import Model
from bast._context import context, system
from bast.database import Database
from bast.models import registry
from bast.models.fields import column_type
from bast.models.migrate import compare_type
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

SYSTEM = system("test")
WEIGHTS = [0.1, 0.2, 1 / 3, 0.1, 16777217.0, 1e-7]
"""None but 0.2's neighbours is a 32-bit float; 0.1 is there twice, so the id settles their order."""
EDGES = [
    -0.1,
    0.1 + 0.2,
    123456789.12345679,
    9007199254740991.0,
    3.5e38,  # past a 32-bit float's range
    1.7976931348623157e308,
    -1.7976931348623157e308,
    2.2250738585072014e-308,
    5e-324,
]


@pytest.fixture
async def reading(database: Database) -> AsyncIterator[Any]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class FpReading(Model):
            weight: float
            spare: float | None = None

            class Meta:
                global_model = True

        registry.configure(features=frozenset(ALL_FEATURES))
        table = registry.metadata.tables[FpReading.__bast__.table_name]
        async with database.engine.begin() as conn:
            await conn.run_sync(table.create)
        try:
            yield FpReading
        finally:
            async with database.engine.begin() as conn:
                await conn.run_sync(table.drop)


async def _save(model: Any, values: list[float]) -> list[int]:
    ids: list[int] = []
    async with context(actor=SYSTEM, org=None):
        for value in values:
            record = model(weight=value, spare=value)
            await record.save()
            ids.append(record.id)
    return ids


async def test_a_float_comes_back_as_the_value_saved(reading: Any) -> None:
    values = [*WEIGHTS, *EDGES]
    await _save(reading, values)
    async with context(actor=SYSTEM, org=None):
        rows = await reading.query().order_by("id").get()
    assert [row.weight for row in rows] == values
    assert [row.spare for row in rows] == values
    assert {type(row.weight) for row in rows} == {float}  # MySQL's DOUBLE gives a Decimal unless told not to


async def test_a_filter_finds_a_float_by_its_value(reading: Any) -> None:
    values = [*WEIGHTS, *EDGES]
    ids = await _save(reading, values)
    async with context(actor=SYSTEM, org=None):
        for value in values:
            found = [row.id for row in await reading.where(weight=value).order_by("id").get()]
            assert found == [id_ for id_, saved in zip(ids, values) if saved == value], value


@pytest.mark.parametrize("order", ["weight", "-weight"])
async def test_paging_by_a_float_visits_every_record_once(reading: Any, order: str) -> None:
    ids = await _save(reading, WEIGHTS)
    seen: list[int] = []
    cursor: str | None = None
    async with context(actor=SYSTEM, org=None):
        expected = [row.id for row in await reading.query().order_by(order).get()]
        for _ in range(len(ids) + 2):  # bounded: the bug returned one record for ever
            page = await reading.query().order_by(order).paginate(first=1, after=cursor)
            seen += [row.id for row in page.items]
            cursor = page.next_cursor
            if cursor is None:
                break
    assert seen == expected
    assert sorted(seen) == sorted(ids)


async def test_a_negative_zero_is_equal_to_the_zero_that_comes_back(reading: Any) -> None:
    """SQLite and MariaDB drop its sign; the two are equal, for Python and for a filter."""
    [id_] = await _save(reading, [-0.0])
    async with context(actor=SYSTEM, org=None):
        [row] = await reading.where(weight=-0.0).get()
    assert (row.id, math.fabs(row.weight)) == (id_, 0.0)


@pytest.mark.parametrize(
    ("dialect", "expected"),
    [
        (sqlite.dialect(), "FLOAT"),
        (postgresql.dialect(), "FLOAT"),
        (mysql.dialect(), "DOUBLE"),
        (mysql.dialect(is_mariadb=True), "DOUBLE"),
        (mssql.dialect(), "FLOAT"),
    ],
    ids=["sqlite", "postgresql", "mysql", "mariadb", "mssql"],
)
def test_a_float_column_is_64_bits_wide_on_each_database(dialect: Any, expected: str) -> None:
    assert str(column_type(float, None).compile(dialect=dialect)) == expected


def _verdict(database: str, reflected: Any, metadata: Any | None = None) -> bool | None:
    ctx = SimpleNamespace(dialect=SimpleNamespace(name=database))
    return compare_type(ctx, None, None, reflected, column_type(float, None) if metadata is None else metadata)


@pytest.mark.parametrize("reflected", [sa.REAL(), sa.DOUBLE(), sa.FLOAT(), sa.FLOAT(precision=24)], ids=repr)
def test_every_sqlite_float_spelling_is_already_right(reflected: Any) -> None:
    assert _verdict("sqlite", reflected) is False


def test_a_sqlite_column_that_is_no_float_is_left_to_alembic() -> None:
    assert _verdict("sqlite", sa.INTEGER()) is None
    assert _verdict("sqlite", sa.NUMERIC(18, 2)) is None
    assert _verdict("sqlite", sa.REAL(), sa.Numeric(18, 2)) is None


@pytest.mark.parametrize(
    ("database", "reflected"),
    [("mysql", mysql.FLOAT()), ("mariadb", mysql.FLOAT()), ("postgresql", sa.REAL()), ("mssql", mssql.REAL())],
)
def test_a_32_bit_column_is_never_called_right(database: str, reflected: Any) -> None:
    assert _verdict(database, reflected) is not False
