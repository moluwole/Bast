"""A saved row of an append-only model (`bast.AppendOnly`, 17tnw2bwru7) is never changed or deleted: Bast refuses it
before any statement however the change reaches the session, and the database refuses raw SQL. On the test database."""

from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from bast import AppendOnly, ChangeLogged, Model, field
from bast._context import Actor, context, system
from bast.auth import CreatedBy, User
from bast.change_log import ChangeEntry
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput
from bast.models import registry
from bast.organizations import Organization
from bast.testing.database import empty_tables
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

SYSTEM = system("t")
REFUSED = "AobEntry is append-only: a saved one is never changed or deleted"


class Shapes:
    def __init__(self) -> None:
        class AobAccount(Model):
            name: str

            class Meta:
                global_model = True

        class AobEntry(AppendOnly):
            memo: str = field(max_length=50)
            code: str | None = field(max_length=20, unique=True, default=None)
            account: AobAccount | None = field(on_delete="restrict")

            class Meta:
                global_model = True

        class AobReceipt(Model):  # a foreign key to an append-only table
            entry: AobEntry

            class Meta:
                global_model = True

        class AobNote(CreatedBy, AppendOnly):
            text: str = field(max_length=50)

            class Meta:
                global_model = True

        class AobMovement(ChangeLogged, AppendOnly):  # a tenant model, whose table name must be quoted
            quantity: int

            class Meta:
                table = "order"

        registry.configure(features=frozenset(ALL_FEATURES))
        self.account, self.entry, self.receipt = AobAccount, AobEntry, AobReceipt
        self.note, self.movement = AobNote, AobMovement


@pytest.fixture
def shapes() -> Iterator[Shapes]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        yield Shapes()


@pytest.fixture
async def db(shapes: Shapes, database: Database) -> AsyncIterator[Database]:
    yield database


async def _saved(model: Any, **values: Any) -> int:
    async with context(actor=SYSTEM, org=None):
        record = model(**values)
        await record.save()
        return record.id


async def _memos(model: Any) -> list[str]:
    async with context(actor=SYSTEM, org=None):
        return [entry.memo for entry in await model.query().order_by("id").get()]


async def test_a_new_row_is_saved(shapes: Shapes, db: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        entry = shapes.entry(memo="first try")
        entry.memo = "a"  # not saved yet: it may still change
        await entry.save()
    assert await _memos(shapes.entry) == ["a"]


async def test_a_second_save_is_refused_with_or_without_a_change(shapes: Shapes, db: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        entry = shapes.entry(memo="a")
        await entry.save()
        with pytest.raises(ConfigurationError, match=REFUSED):
            await entry.save()
    async with context(actor=SYSTEM, org=None):
        entry = await shapes.entry.query().first_or_fail()
        entry.memo = "b"
        with pytest.raises(ConfigurationError, match=REFUSED):
            await entry.save()
        entry.memo = "a"  # put back, so that the context can commit
    assert await _memos(shapes.entry) == ["a"]


async def test_delete_is_refused(shapes: Shapes, db: Database) -> None:
    await _saved(shapes.entry, memo="a")
    async with context(actor=SYSTEM, org=None):
        entry = await shapes.entry.query().first_or_fail()
        with pytest.raises(ConfigurationError, match=REFUSED):
            await entry.delete()
    assert await _memos(shapes.entry) == ["a"]


async def test_a_change_the_commit_would_write_is_refused(shapes: Shapes, db: Database) -> None:
    await _saved(shapes.entry, memo="a")
    with pytest.raises(ConfigurationError, match=REFUSED):
        async with context(actor=SYSTEM, org=None):
            (await shapes.entry.query().first_or_fail()).memo = "b"
    assert await _memos(shapes.entry) == ["a"]


async def test_a_session_delete_and_a_merge_are_refused(shapes: Shapes, db: Database) -> None:
    entry_id = await _saved(shapes.entry, memo="a")
    with pytest.raises(ConfigurationError, match=REFUSED):
        async with context(actor=SYSTEM, org=None) as ctx:
            await ctx.session.delete(await shapes.entry.query().first_or_fail())
            await ctx.session.flush()
    with pytest.raises(ConfigurationError, match=REFUSED):
        async with context(actor=SYSTEM, org=None) as ctx:
            await ctx.session.merge(shapes.entry(id=entry_id, memo="b"))
            await ctx.session.flush()
    assert await _memos(shapes.entry) == ["a"]


async def test_a_bulk_update_is_refused(shapes: Shapes, db: Database) -> None:
    await _saved(shapes.entry, memo="a")
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(ConfigurationError, match="AobEntry is append-only"):
            await shapes.entry.where(memo="a").update(memo="b")


@pytest.mark.parametrize("statement", ["UPDATE aob_entries SET memo = 'b'", "DELETE FROM aob_entries"])
async def test_raw_sql_is_refused_by_the_database(shapes: Shapes, db: Database, statement: str) -> None:
    await _saved(shapes.entry, memo="a")
    with pytest.raises(DBAPIError, match="aob_entries is append-only"):
        async with db.engine.begin() as conn:
            await conn.execute(sa.text(statement))
    assert await _memos(shapes.entry) == ["a"]


async def test_an_upsert_is_refused(shapes: Shapes, db: Database) -> None:
    entry_id = await _saved(shapes.entry, memo="a")
    columns = "INSERT INTO aob_entries (id, memo, created_at, updated_at) VALUES (:id, 'b', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
    statement = {
        "postgresql": f"{columns} ON CONFLICT (id) DO UPDATE SET memo = 'b'",
        "sqlite": columns.replace("INSERT", "INSERT OR REPLACE", 1),
        "mysql": f"{columns} ON DUPLICATE KEY UPDATE memo = 'b'",
        "mssql": "MERGE aob_entries AS t USING (SELECT :id AS id) AS s ON t.id = s.id WHEN MATCHED THEN UPDATE SET memo = 'b';",
    }[db.engine.dialect.name.replace("mariadb", "mysql")]
    with pytest.raises(DBAPIError, match="aob_entries is append-only"):
        async with db.engine.begin() as conn:
            await conn.execute(sa.text(statement), {"id": entry_id})
    assert await _memos(shapes.entry) == ["a"]


async def test_an_insert_with_an_id_of_its_own_is_taken(shapes: Shapes, db: Database) -> None:
    entry_id = await _saved(shapes.entry, memo="a")
    if db.engine.dialect.name != "mssql":  # SQL Server gives the ids itself
        async with context(actor=SYSTEM, org=None):
            await shapes.entry(id=entry_id + 10, memo="b").save()
        assert await _memos(shapes.entry) == ["a", "b"]


async def test_deleting_what_a_row_points_at_is_refused(shapes: Shapes, db: Database) -> None:
    account_id = await _saved(shapes.account, name="cash")
    await _saved(shapes.entry, memo="a", account_id=account_id)
    with pytest.raises(InvalidInput, match="still referenced"):
        async with context(actor=SYSTEM, org=None):
            await (await shapes.account.query().first_or_fail()).delete()
    async with context(actor=SYSTEM, org=None):
        assert (await shapes.entry.query().first_or_fail()).account_id == account_id


async def test_a_user_who_wrote_a_row_can_be_soft_deleted_but_not_hard_deleted(shapes: Shapes, db: Database) -> None:
    user_id = await _saved(User, name="Ada", email="ada@example.com", password_hash="x")
    async with context(actor=Actor(type="user", id=str(user_id)), org=None):
        await shapes.note(text="a").save()
    with pytest.raises(InvalidInput, match="still referenced"):
        async with context(actor=SYSTEM, org=None):
            await (await User.query().first_or_fail()).force_delete()
    async with context(actor=SYSTEM, org=None):
        await (await User.query().first_or_fail()).soft_delete()
    async with context(actor=SYSTEM, org=None):
        assert (await shapes.note.query().first_or_fail()).created_by_id == user_id


async def test_a_change_logged_one_records_that_it_was_created(shapes: Shapes, db: Database) -> None:
    organization_id = await _saved(Organization, name="Acme", slug="acme")
    async with context(actor=SYSTEM, org=organization_id):
        movement = shapes.movement(quantity=3)
        await movement.save()
        with pytest.raises(ConfigurationError, match="AobMovement is append-only"):
            await movement.delete()
        [logged] = await ChangeEntry.for_record(movement).get()
    assert (logged.action, logged.changes["after"]["quantity"]) == ("created", 3)


async def test_a_table_whose_name_needs_quoting(shapes: Shapes, db: Database) -> None:
    organization_id = await _saved(Organization, name="Acme", slug="acme")
    async with context(actor=SYSTEM, org=organization_id):
        await shapes.movement(quantity=3).save()
    with pytest.raises(DBAPIError, match="order is append-only"):
        async with db.engine.begin() as conn:
            await conn.execute(shapes.movement.__table__.delete())


async def test_the_test_plugin_empties_them_and_leaves_them_protected(
    shapes: Shapes, db: Database, tmp_path: Path
) -> None:
    for _ in range(2):  # the second time, ids have started again at 1
        entry_id = await _saved(shapes.entry, memo="a")
        assert entry_id == 1
        await _saved(shapes.receipt, entry_id=entry_id)
        await empty_tables(db.engine, allowed_root=tmp_path)
        assert await _memos(shapes.entry) == []
    await _saved(shapes.entry, memo="a")
    for statement in ("UPDATE aob_entries SET memo = 'b'", "DELETE FROM aob_entries"):
        with pytest.raises(DBAPIError, match="aob_entries is append-only"):
            async with db.engine.begin() as conn:
                await conn.execute(sa.text(statement))
