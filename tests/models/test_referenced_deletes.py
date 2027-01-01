"""Deleting a record other rows still point at (17tnw2buwg0), on the test database.

PostgreSQL, MySQL, MariaDB and SQL Server refuse it through the foreign key. On SQLite, whose foreign keys Bast leaves
off, Bast looks for those rows at the end of the delete's flush and refuses the same way.
"""

from collections.abc import AsyncIterator, Generator, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from bast import ChangeLogged, Model, SoftDelete, field
from bast._context import context, system
from bast.audit import AuditEntry
from bast.auth import User
from bast.change_log import ChangeEntry
from bast.database import Database
from bast.errors import InvalidInput
from bast.models import on_delete, registry
from bast.organizations import Membership, Organization
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

ALL = frozenset(ALL_FEATURES)
SYSTEM = system("t")
REFUSED = "^This {} is still referenced by other records$"


class Shapes:
    """A shelf with a book that points at it (no action), a soft-deletable card (restrict), a tenant loan (restrict)
    and a bin that cascades from it and is pointed at by a tag; and a self-referencing node that cascades from it."""

    def __init__(self) -> None:
        class RdShelf(ChangeLogged):
            name: str

            class Meta:
                global_model = True

        class RdBook(Model):
            title: str
            shelf: RdShelf | None

            class Meta:
                global_model = True

        class RdCard(SoftDelete):
            note: str
            shelf: RdShelf | None = field(on_delete="restrict")

            class Meta:
                global_model = True

        class RdLoan(Model):  # a tenant row that points at a global record
            note: str
            shelf: RdShelf | None = field(on_delete="restrict")

        class RdBin(Model):
            name: str
            shelf: RdShelf | None = field(on_delete="cascade")

            class Meta:
                global_model = True

        class RdTag(Model):
            name: str
            bin: RdBin | None

            class Meta:
                global_model = True

        class RdAtlas(Model):  # cascades from the shelf too, and points at a bin: deleted before the bins, by name
            name: str
            shelf: RdShelf | None = field(on_delete="cascade")
            bin: RdBin | None

            class Meta:
                global_model = True

        class RdClip(Model):  # the same, deleted after the bins
            name: str
            shelf: RdShelf | None = field(on_delete="cascade")
            bin: RdBin | None = field(on_delete="restrict")

            class Meta:
                global_model = True

        class RdDecal(Model):  # as the clip, but its relation to the bin has an action of its own
            name: str
            shelf: RdShelf | None = field(on_delete="cascade")
            bin: RdBin | None = field(on_delete="cascade")

            class Meta:
                global_model = True

        class RdEmblem(Model):  # the same, with the other action
            name: str
            shelf: RdShelf | None = field(on_delete="cascade")
            bin: RdBin | None = field(on_delete="set_null")

            class Meta:
                global_model = True

        class RdNode(Model):
            name: str
            parent: "RdNode | None"
            shelf: RdShelf | None = field(on_delete="cascade")

            class Meta:
                global_model = True

        registry.configure(features=ALL)
        self.Shelf, self.Book, self.Card, self.Loan = RdShelf, RdBook, RdCard, RdLoan
        self.Bin, self.Tag, self.Node, self.Atlas, self.Clip = RdBin, RdTag, RdNode, RdAtlas, RdClip
        self.Decal, self.Emblem = RdDecal, RdEmblem
        self.all: list[type[Model]] = [
            RdShelf, RdBook, RdCard, RdLoan, RdBin, RdTag, RdNode, RdAtlas, RdClip, RdDecal, RdEmblem
        ]  # fmt: skip


@pytest.fixture
def models() -> Iterator[Shapes]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        yield Shapes()


@pytest.fixture
async def m(database: Database, models: Shapes) -> AsyncIterator[Shapes]:
    tables = [model.__table__ for model in models.all]
    async with database.engine.begin() as conn:
        await conn.run_sync(lambda sync: registry.metadata.create_all(sync, tables=tables))
    try:
        yield models
    finally:
        async with database.engine.begin() as conn:
            await conn.run_sync(lambda sync: registry.metadata.drop_all(sync, tables=tables))


async def _saved(*records: Model, org: int | None = None) -> None:
    async with context(actor=SYSTEM, org=org) as ctx:
        ctx.session.add_all(records)


async def _delete(model: type[Model], id_: int, org: int | None = None) -> None:
    async with context(actor=SYSTEM, org=org):
        await (await model.find_or_fail(id_)).delete()


async def _ids(model: type[Model], org: int | None = None) -> set[int]:
    async with context(actor=SYSTEM, org=org):
        return {record.id for record in await model.query().get()}


@contextmanager
def _statements(database: Database) -> Generator[list[str]]:
    seen: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        seen.append(statement)

    event.listen(database.engine.sync_engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", record)


async def test_many_records_deleted_in_one_flush_are_refused_when_one_is_referenced(
    m: Shapes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The referenced one is in the last chunk of the check."""
    monkeypatch.setattr(on_delete, "_CHUNK", 2)
    shelves = [m.Shelf(name=str(n)) for n in range(5)]
    await _saved(*shelves)
    await _saved(m.Book(title="b", shelf_id=shelves[-1].id))
    with pytest.raises(IntegrityError):
        async with context(actor=SYSTEM, org=None) as ctx:
            for shelf in await m.Shelf.query().order_by("id").get():
                await ctx.session.delete(shelf)
            await ctx.session.flush()
    assert await _ids(m.Shelf) == {shelf.id for shelf in shelves}


async def test_many_unreferenced_records_are_checked_together(
    database: Database, m: Shapes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One query per foreign key that points at the model (three) and chunk of ids (three) on SQLite, none anywhere else."""
    monkeypatch.setattr(on_delete, "_CHUNK", 2)
    await _saved(*[m.Bin(name=str(n)) for n in range(5)])
    async with context(actor=SYSTEM, org=None) as ctx:
        for box in await m.Bin.query().get():
            await ctx.session.delete(box)
        with _statements(database) as seen:
            await ctx.session.flush()
    reads = [statement for statement in seen if statement.lstrip().upper().startswith("SELECT")]
    checks = [statement for statement in reads if "rd_decals.id" not in statement]  # that one is the cascade's own
    assert len(checks) == (9 if database.engine.dialect.name == "sqlite" else 0), seen
    assert await _ids(m.Bin) == set()


async def test_another_organizations_row_blocks_without_revealing_whose_it_is(m: Shapes) -> None:
    shelf = m.Shelf(name="s")
    acme, other = Organization(name="Acme", slug="acme"), Organization(name="Other", slug="other")
    await _saved(shelf, acme, other)
    await _saved(m.Loan(note="secret", shelf_id=shelf.id), org=other.id)
    with pytest.raises(InvalidInput, match=REFUSED.format("RdShelf")) as raised:
        await _delete(m.Shelf, shelf.id, org=acme.id)
    assert not raised.value.details  # what the caller sees: the message above and nothing more
    assert (raised.value.__cause__, raised.value.__context__) == (None, None)
    assert await _ids(m.Shelf) == {shelf.id}


async def test_a_soft_deleted_row_still_blocks(m: Shapes) -> None:
    shelf = m.Shelf(name="s")
    await _saved(shelf)
    card = m.Card(note="c", shelf_id=shelf.id)
    await _saved(card)
    async with context(actor=SYSTEM, org=None):
        await (await m.Card.find_or_fail(card.id)).soft_delete()
    with pytest.raises(InvalidInput, match=REFUSED.format("RdShelf")):
        await _delete(m.Shelf, shelf.id)


async def test_a_row_that_points_at_a_cascaded_child_refuses_the_whole_delete(m: Shapes) -> None:
    shelf = m.Shelf(name="s")
    await _saved(shelf)
    box = m.Bin(name="b", shelf_id=shelf.id)
    await _saved(box)
    await _saved(m.Tag(name="t", bin_id=box.id))
    with pytest.raises(InvalidInput, match=REFUSED.format("RdShelf")):
        await _delete(m.Shelf, shelf.id)
    assert (await _ids(m.Shelf), await _ids(m.Bin)) == ({shelf.id}, {box.id})


async def _two_paths(m: Shapes, second: type[Model]) -> int:
    """A shelf whose delete cascades to a bin and to a `second` row, which also points at the bin."""
    shelf = m.Shelf(name="s")
    await _saved(shelf)
    box = m.Bin(name="b", shelf_id=shelf.id)
    await _saved(box)
    await _saved(second(name="x", shelf_id=shelf.id, bin_id=box.id))
    return shelf.id


async def test_a_cascade_that_reaches_the_referring_row_first_goes_through(m: Shapes) -> None:
    await _delete(m.Shelf, await _two_paths(m, m.Atlas))
    assert (await _ids(m.Shelf), await _ids(m.Bin), await _ids(m.Atlas)) == (set(), set(), set())


async def test_a_cascade_that_reaches_the_referenced_row_first_is_refused_except_on_postgresql(
    database: Database, m: Shapes
) -> None:
    """SQLite answers as SQL Server does, where Bast cascades in the same order; PostgreSQL checks at the end."""
    shelf_id = await _two_paths(m, m.Clip)
    if database.engine.dialect.name == "postgresql":
        await _delete(m.Shelf, shelf_id)
        assert await _ids(m.Shelf) == set()
        return
    with pytest.raises(InvalidInput, match=REFUSED.format("RdShelf")):
        await _delete(m.Shelf, shelf_id)
    assert (await _ids(m.Shelf), len(await _ids(m.Bin)), len(await _ids(m.Clip))) == ({shelf_id}, 1, 1)


async def test_that_cascade_goes_through_once_the_referring_rows_are_deleted_first(m: Shapes) -> None:
    """The first way out docs/models.md gives, on every database."""
    shelf_id = await _two_paths(m, m.Clip)
    async with context(actor=SYSTEM, org=None):
        for clip in await m.Clip.query().get():
            await clip.delete()
        await (await m.Shelf.find_or_fail(shelf_id)).delete()
    assert (await _ids(m.Shelf), await _ids(m.Bin), await _ids(m.Clip)) == (set(), set(), set())


@pytest.mark.parametrize("second", ["Decal", "Emblem"])
async def test_that_cascade_goes_through_when_the_second_relation_has_its_own_action(m: Shapes, second: str) -> None:
    """The second way out docs/models.md gives (`cascade`, `set_null`), on every database."""
    model: type[Model] = getattr(m, second)
    await _delete(m.Shelf, await _two_paths(m, model))
    assert (await _ids(m.Shelf), await _ids(m.Bin), await _ids(model)) == (set(), set(), set())


async def test_a_child_deleted_in_the_same_flush_does_not_block(m: Shapes) -> None:
    shelf = m.Shelf(name="s")
    await _saved(shelf)
    book = m.Book(title="b", shelf_id=shelf.id)
    await _saved(book)
    async with context(actor=SYSTEM, org=None) as ctx:
        found, child = await m.Shelf.find_or_fail(shelf.id), await m.Book.find_or_fail(book.id)
        await ctx.session.delete(found)
        await ctx.session.delete(child)
    assert (await _ids(m.Shelf), await _ids(m.Book)) == (set(), set())


async def test_a_child_moved_away_in_the_same_flush_does_not_block(m: Shapes) -> None:
    shelf, spare = m.Shelf(name="s"), m.Shelf(name="spare")
    await _saved(shelf, spare)
    book = m.Book(title="b", shelf_id=shelf.id)
    await _saved(book)
    async with context(actor=SYSTEM, org=None):
        moved = await m.Book.find_or_fail(book.id)
        found = await m.Shelf.find_or_fail(shelf.id)
        setattr(moved, "shelf_id", spare.id)  # noqa: B010
        await found.delete()
    assert await _ids(m.Shelf) == {spare.id}


async def test_a_row_that_points_at_another_of_its_own_model_blocks(m: Shapes) -> None:
    top = m.Node(name="top")
    await _saved(top)
    await _saved(m.Node(name="leaf", parent_id=top.id))
    with pytest.raises(InvalidInput, match=REFUSED.format("RdNode")):
        await _delete(m.Node, top.id)


async def test_a_cascaded_row_that_points_at_itself_is_deleted_except_on_mysql_and_mariadb(
    database: Database, m: Shapes
) -> None:
    shelf = m.Shelf(name="s")
    await _saved(shelf)
    node = m.Node(name="loop", shelf_id=shelf.id)
    await _saved(node)
    async with context(actor=SYSTEM, org=None):
        found = await m.Node.find_or_fail(node.id)
        setattr(found, "parent_id", node.id)  # noqa: B010
        await found.save()
    if database.engine.dialect.name in ("mysql", "mariadb"):
        with pytest.raises(InvalidInput, match=REFUSED.format("RdShelf")):
            await _delete(m.Shelf, shelf.id)
    else:
        await _delete(m.Shelf, shelf.id)
        assert await _ids(m.Node) == set()


async def test_a_refused_delete_saves_nothing_else_of_its_flush(database: Database, m: Shapes) -> None:
    """Nor does it write a change-log entry, of the delete or of the new record: it is refused before that."""
    shelf = m.Shelf(name="s")
    await _saved(shelf)
    await _saved(m.Book(title="b", shelf_id=shelf.id))
    async with context(actor=SYSTEM, org=None):
        before = len(await ChangeEntry.query().get())
    with _statements(database) as seen, pytest.raises(InvalidInput, match=REFUSED.format("RdShelf")):
        async with context(actor=SYSTEM, org=None) as ctx:
            found = await m.Shelf.find_or_fail(shelf.id)
            ctx.session.add(m.Shelf(name="new"))
            await found.delete()
    assert not [statement for statement in seen if f"INTO {ChangeEntry.__table__.name}" in statement], seen
    assert await _ids(m.Shelf) == {shelf.id}
    async with context(actor=SYSTEM, org=None):
        assert len(await ChangeEntry.query().get()) == before


async def _account() -> tuple[int, int]:
    user = User(email="ada@example.test", password_hash="x", name="Ada")
    org = Organization(name="Acme", slug="acme")
    await _saved(user, org)
    await _saved(Membership(user_id=user.id, organization_id=org.id, role="owner"), org=org.id)
    return user.id, org.id


@pytest.mark.parametrize("which", ["User", "Organization"])
async def test_a_referenced_user_or_organization_is_not_force_deleted(m: Shapes, which: str) -> None:
    user_id, org_id = await _account()
    model, id_ = (User, user_id) if which == "User" else (Organization, org_id)
    with pytest.raises(InvalidInput, match=REFUSED.format(which)):
        async with context(actor=SYSTEM, org=None):
            await (await model.find_or_fail(id_)).force_delete()
    async with context(actor=SYSTEM, org=None) as ctx:  # the membership, and the audit entry of writing it
        for referring in (Membership, AuditEntry):
            await ctx.session.execute(sa.delete(referring.__table__))
        await (await model.find_or_fail(id_)).force_delete()
    assert await _ids(model) == set()


async def test_a_tenant_models_row_blocks_its_organization(m: Shapes) -> None:
    """Its `organization_id` is a foreign key without a relation."""
    org = Organization(name="Acme", slug="acme")
    await _saved(org)
    await _saved(m.Loan(note="n"), org=org.id)
    with pytest.raises(InvalidInput, match=REFUSED.format("Organization")):
        async with context(actor=SYSTEM, org=None):
            await (await Organization.find_or_fail(org.id)).force_delete()


async def test_a_soft_delete_of_a_referenced_user_is_not_refused(m: Shapes) -> None:
    user_id, _ = await _account()
    async with context(actor=SYSTEM, org=None):
        await (await User.find_or_fail(user_id)).soft_delete()
    assert await _ids(User) == set()


async def test_the_refusal_is_the_one_sqlite_gives_with_its_foreign_keys_on(database: Database, m: Shapes) -> None:
    """An app that turned them on itself sees no difference."""
    if database.engine.dialect.name != "sqlite":
        pytest.skip("SQLite's own setting")
    shelf = m.Shelf(name="s")
    await _saved(shelf)
    await _saved(m.Book(title="b", shelf_id=shelf.id))
    with pytest.raises(InvalidInput, match=REFUSED.format("RdShelf")) as off:
        await _delete(m.Shelf, shelf.id)

    def enforce(connection: Any, record: Any) -> None:
        connection.execute("PRAGMA foreign_keys = ON").close()

    event.listen(database.engine.sync_engine, "connect", enforce)
    await database.engine.dispose()
    with pytest.raises(InvalidInput, match=REFUSED.format("RdShelf")) as on:
        await _delete(m.Shelf, shelf.id)
    assert on.value.database is not None and on.value.database.code == "SQLITE_CONSTRAINT_FOREIGNKEY"
    assert off.value.database == on.value.database
