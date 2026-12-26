"""A value the database refuses is `InvalidInput` on every database, with no SQL and no value (17tnw2bvkjp, part 1).

Every refusal here is the real driver's: the drivers share no error class for it (asyncpg gives a bare `DBAPIError`,
pyodbc a `ProgrammingError`, asyncmy a `DataError` or an `OperationalError`). A SQL expression set on a field is not
checked against the model before the flush, so it is how these tests get a wrong value as far as the database."""

import traceback
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError

from bast import Model, field
from bast._context import context, current_context, system
from bast.database import Database
from bast.database.refusal import is_refused_value
from bast.errors import InvalidInput
from bast.models import registry
from bast.organizations import Organization
from tests.support.shop_models import Customer, Order

SYSTEM = system("test")
SECRET = "secret-value"
TOO_LONG = SECRET * 5


@pytest.fixture(autouse=True)
def models() -> Iterator[dict[str, Any]]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class RvParent(Model):
            name: str

            class Meta:
                global_model = True

        class RvItem(Model):
            title: str = field(max_length=20)
            code: str = field(max_length=20, unique=True)
            n: int = 0
            data: dict[str, Any] = field(default={})
            parent: RvParent | None

            class Meta:
                global_model = True

        yield {"item": RvItem, "parent": RvParent}


def dialect(database: Database) -> str:
    engine = database.engine.dialect
    return "mariadb" if getattr(engine, "is_mariadb", False) else engine.name


def too_long() -> Any:
    return sa.literal(TOO_LONG, sa.Text())


def not_a_number() -> Any:
    return sa.cast(sa.literal(SECRET), sa.BigInteger())


def assert_clean(error: BaseException) -> None:
    """Nothing of the statement or the value is on the error or chained to it."""
    assert [error.__cause__, error.__context__] == [None, None]
    said = "".join(traceback.format_exception_only(error)) + repr(vars(error))
    assert SECRET not in said and "INSERT" not in said and "UPDATE" not in said


async def saved(item: Any, **values: Any) -> int:
    async with context(actor=SYSTEM, org=None):
        record = item(**{"title": "one", "code": "a", **values})
        await record.save()
        return record.id


@pytest.mark.parametrize(("name", "value"), [("title", too_long), ("n", not_a_number)])
async def test_a_value_the_database_refuses_is_invalid_input(
    models: dict[str, Any], database: Database, name: str, value: Any
) -> None:
    if dialect(database) == "sqlite":
        pytest.skip("SQLite stores it")
    with pytest.raises(InvalidInput, match="value the database cannot store") as raised:
        async with context(actor=SYSTEM, org=None):
            await models["item"](**{"title": "one", "code": "a", name: value()}).save()
    assert_clean(raised.value)
    assert raised.value.database is not None and raised.value.database.code is not None


async def test_json_that_cannot_be_written_is_invalid_input(models: dict[str, Any], database: Database) -> None:
    with pytest.raises(InvalidInput) as raised:
        async with context(actor=SYSTEM, org=None):
            await models["item"](title="one", code="a", data={SECRET: object()}).save()
    assert_clean(raised.value)


async def test_json_the_database_refuses_is_invalid_input(models: dict[str, Any], database: Database) -> None:
    if dialect(database) in ("sqlite", "mssql"):
        pytest.skip("stores NaN in JSON")
    with pytest.raises(InvalidInput) as raised:
        async with context(actor=SYSTEM, org=None):
            await models["item"](title="one", code="a", data={SECRET: float("nan")}).save()
    assert_clean(raised.value)


async def test_update_answers_a_refused_value_the_same_way(models: dict[str, Any], database: Database) -> None:
    await saved(models["item"])
    with pytest.raises(InvalidInput) as raised:
        async with context(actor=SYSTEM, org=None):
            await models["item"].query().update(data={SECRET: object()})
    assert_clean(raised.value)


async def test_a_type_sqlite_cannot_bind_is_invalid_input(models: dict[str, Any], database: Database) -> None:
    if dialect(database) != "sqlite":
        pytest.skip("SQLite's own error")
    with pytest.raises(InvalidInput) as raised:
        async with context(actor=SYSTEM, org=None):
            await models["item"](title=sa.literal(object(), sa.types.NullType()), code="a").save()
    assert_clean(raised.value)


async def test_a_change_never_saved_is_answered_the_same_way_as_the_context_ends(
    models: dict[str, Any], database: Database
) -> None:
    if dialect(database) == "sqlite":
        pytest.skip("SQLite stores it")
    item_id = await saved(models["item"])
    with pytest.raises(InvalidInput) as raised:
        async with context(actor=SYSTEM, org=None):
            (await models["item"].find_or_fail(item_id)).title = too_long()
    assert_clean(raised.value)


async def test_a_unique_clash_never_saved_is_invalid_input_as_the_context_ends(
    models: dict[str, Any], database: Database
) -> None:
    await saved(models["item"], code=SECRET)
    item_id = await saved(models["item"], code="b")
    with pytest.raises(InvalidInput, match="conflicts") as raised:
        async with context(actor=SYSTEM, org=None):
            (await models["item"].find_or_fail(item_id)).code = SECRET
    assert_clean(raised.value)


async def test_a_missing_parent_never_saved_is_invalid_input_as_the_context_ends(
    models: dict[str, Any], database: Database
) -> None:
    if dialect(database) == "sqlite":
        pytest.skip("Bast leaves SQLite's foreign keys off")
    item_id = await saved(models["item"])
    with pytest.raises(InvalidInput, match="conflicts") as raised:
        async with context(actor=SYSTEM, org=None):
            (await models["item"].find_or_fail(item_id)).parent_id = 987654
    assert_clean(raised.value)


async def test_a_change_a_query_writes_first_is_answered_the_same_way(
    models: dict[str, Any], database: Database
) -> None:
    await saved(models["item"], code=SECRET)
    item_id = await saved(models["item"], code="b")
    with pytest.raises(InvalidInput, match="conflicts") as raised:
        async with context(actor=SYSTEM, org=None):
            (await models["item"].find_or_fail(item_id)).code = SECRET
            await models["item"].query().get()
    assert_clean(raised.value)


async def test_a_change_the_reference_check_of_an_update_writes_first_is_answered_the_same_way(
    models: dict[str, Any], database: Database
) -> None:
    item = models["item"]
    async with context(actor=SYSTEM, org=None):
        organization = Organization(name="Acme", slug="acme")
        await organization.save()
    async with context(actor=SYSTEM, org=organization.id):
        customer = Customer(name="Ada", email="ada@example.test")
        await customer.save()
    await saved(item, code=SECRET)
    other = await saved(item, code="b")
    with pytest.raises(InvalidInput, match="A change made in this context conflicts") as raised:
        async with context(actor=SYSTEM, org=organization.id):
            (await item.find_or_fail(other)).code = SECRET
            await Order.query().update(customer_id=customer.id)
    assert_clean(raised.value)


async def test_a_change_the_app_s_own_statement_writes_first_is_answered_as_the_context_ends(
    models: dict[str, Any], database: Database
) -> None:
    item = models["item"]
    await saved(item, code=SECRET)
    other = await saved(item, code="b")
    with pytest.raises(InvalidInput, match="A change made in this context conflicts") as raised:
        async with context(actor=SYSTEM, org=None) as ctx:
            (await item.find_or_fail(other)).code = SECRET
            await ctx.session.execute(sa.select(item))
    assert_clean(raised.value)


@pytest.mark.parametrize("statement", ["SELECT * FROM rv_no_such_table", "SELEC 1"])
async def test_a_wrong_statement_is_not_a_refused_value(database: Database, statement: str) -> None:
    async with database.engine.connect() as connection:
        with pytest.raises(DBAPIError) as raised:
            await connection.execute(sa.text(statement))
    assert not is_refused_value(raised.value)


async def test_a_lost_connection_is_not_a_refused_value(models: dict[str, Any], database: Database) -> None:
    name = dialect(database)
    if name == "sqlite":
        pytest.skip("SQLite has no connection to lose")
    find, kill = {
        "postgresql": ("SELECT pg_backend_pid()", "SELECT pg_terminate_backend({})"),
        "mysql": ("SELECT CONNECTION_ID()", "KILL {}"),
        "mariadb": ("SELECT CONNECTION_ID()", "KILL {}"),
        "mssql": ("SELECT @@SPID", "KILL {}"),
    }[name]
    item_id = await saved(models["item"])
    with pytest.raises(DBAPIError) as raised:
        async with context(actor=SYSTEM, org=None):
            (await models["item"].find_or_fail(item_id)).title = "two"
            session = current_context().session
            with session.no_autoflush:
                connection_id = (await session.execute(sa.text(find))).scalar_one()
            async with database.engine.connect() as other:
                other = await other.execution_options(isolation_level="AUTOCOMMIT")
                await other.execute(sa.text(kill.format(int(connection_id))))
    assert not is_refused_value(raised.value)


class _Orig(Exception):
    def __init__(self, *args: Any, **attributes: Any) -> None:
        super().__init__(*args)
        for name, value in attributes.items():
            setattr(self, name, value)


@pytest.mark.parametrize(
    "error",
    [
        ProgrammingError("INSERT", {}, _Orig("42000", "[42000] [SQL Server]Incorrect syntax near '(8114)'. (102) (SQLExecDirectW)")),
        ProgrammingError("INSERT", {}, _Orig("42000", "[42000] [SQL Server]Incorrect syntax near '(2628) (SQLExecDirectW)'. (102) (SQLExecDirectW)")),
        ProgrammingError("INSERT", {}, _Orig("no such table: Error binding parameter 1")),
        OperationalError("UPDATE", {}, _Orig(2006, "MySQL server has gone away (1292)")),
        DBAPIError("UPDATE", {}, _Orig("gone", sqlstate="22001"), connection_invalidated=True),
    ],
    ids=["mssql-number-in-text", "mssql-ending-in-text", "sqlite-words-in-text", "mysql-number-in-text", "lost"],
)
def test_a_number_or_words_inside_the_message_are_not_read(error: DBAPIError) -> None:
    assert not is_refused_value(error)


@pytest.mark.parametrize(("number", "refused"), [(1292, True), (3140, True), (1205, False), (1064, False)])
def test_a_mysql_driver_that_gives_no_sqlstate_is_read_by_its_number(number: int, refused: bool) -> None:
    """asyncmy before 0.2.14."""
    assert is_refused_value(OperationalError("UPDATE", {}, _Orig(number, f"Incorrect value: '{SECRET}'"))) is refused
