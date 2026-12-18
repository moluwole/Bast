"""Soft delete and `on_delete` (17tnw2bu95x): the soft-delete flip is an UPDATE through `save()`, so no `on_delete`
rule fires and no child row changes, whatever the rule (set_null, cascade or restrict). `force_delete()` is a hard
delete and runs the rule exactly as `delete()` does: the foreign key's clause on PostgreSQL, MySQL and MariaDB, Bast's
emulation in the flush on SQLite and SQL Server. A cascade child that is itself `SoftDelete` is hard-deleted by its
parent's `force_delete()`, not soft-deleted. On the test database (SQLite file, or `TEST_DATABASE_URL`).
"""

from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import sqlalchemy as sa

from bast import Model, SoftDelete, field
from bast._context import context, system
from bast.auth import User
from bast.database import Database
from bast.errors import InvalidInput
from bast.models import registry
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

ALL = frozenset(ALL_FEATURES)
SYSTEM = system("t")


class Shapes:
    """A soft-deletable parent with a set_null, a cascade, a restrict and a soft-deletable cascade child, and an
    app model that cascades from the built-in `User`."""

    def __init__(self) -> None:
        class SdParent(SoftDelete):
            name: str

            class Meta:
                global_model = True

        class SdNulled(Model):
            note: str
            parent: SdParent | None = field(on_delete="set_null")

            class Meta:
                global_model = True

        class SdCascaded(Model):
            note: str
            parent: SdParent | None = field(on_delete="cascade")

            class Meta:
                global_model = True

        class SdPinned(Model):
            note: str
            parent: SdParent | None = field(on_delete="restrict")

            class Meta:
                global_model = True

        class SdSoftChild(SoftDelete):
            note: str
            parent: SdParent | None = field(on_delete="cascade")

            class Meta:
                global_model = True

        class SdUserNote(Model):
            note: str
            owner: User | None = field(on_delete="cascade")

            class Meta:
                global_model = True

        registry.configure(features=ALL)
        self.Parent, self.Nulled, self.Cascaded = SdParent, SdNulled, SdCascaded
        self.Pinned, self.SoftChild, self.UserNote = SdPinned, SdSoftChild, SdUserNote
        self.all: list[type[Model]] = [SdParent, SdNulled, SdCascaded, SdPinned, SdSoftChild, SdUserNote]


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


async def _children(m: Shapes) -> dict[str, int]:
    """One parent with a child of every kind, as ids."""
    async with context(actor=SYSTEM, org=None) as ctx:
        parent = m.Parent(name="p")
        ctx.session.add(parent)
        await ctx.session.flush()
        rows = {
            "nulled": m.Nulled(note="n", parent_id=parent.id),
            "cascaded": m.Cascaded(note="c", parent_id=parent.id),
            "pinned": m.Pinned(note="r", parent_id=parent.id),
            "soft": m.SoftChild(note="s", parent_id=parent.id),
        }
        ctx.session.add_all(rows.values())
        await ctx.session.flush()
        return {"parent": parent.id, **{name: row.id for name, row in rows.items()}}


async def _row(model: type[Model], id_: int) -> Any:
    """The row's columns straight from the database (no soft-delete filter), None when the row is gone."""
    async with context(actor=SYSTEM, org=None) as ctx:
        result = await ctx.session.execute(sa.select(model.__table__).where(model.__table__.c.id == id_))
        return result.mappings().first()


async def test_soft_delete_leaves_set_null_and_cascade_children_untouched(m: Shapes) -> None:
    ids = await _children(m)
    async with context(actor=SYSTEM, org=None):
        await (await m.Parent.find_or_fail(ids["parent"])).soft_delete()
    parent = await _row(m.Parent, ids["parent"])
    assert parent is not None and parent["is_deleted"] is True
    for name, model in (("nulled", m.Nulled), ("cascaded", m.Cascaded), ("soft", m.SoftChild)):
        row = await _row(model, ids[name])
        assert row is not None, name
        assert row["parent_id"] == ids["parent"], name
    soft_child = await _row(m.SoftChild, ids["soft"])
    assert soft_child["is_deleted"] is False  # the cascade child was not soft-deleted either


async def test_soft_delete_is_not_blocked_by_a_restrict_child(m: Shapes) -> None:
    ids = await _children(m)
    async with context(actor=SYSTEM, org=None):
        await (await m.Parent.find_or_fail(ids["parent"])).soft_delete()
    pinned = await _row(m.Pinned, ids["pinned"])
    assert pinned is not None and pinned["parent_id"] == ids["parent"]
    assert (await _row(m.Parent, ids["parent"]))["is_deleted"] is True


async def test_force_delete_fires_set_null_and_cascade(m: Shapes) -> None:
    """With no restrict child (it would refuse the delete): set_null clears the reference, cascade deletes."""
    async with context(actor=SYSTEM, org=None) as ctx:
        parent = m.Parent(name="p")
        ctx.session.add(parent)
        await ctx.session.flush()
        nulled = m.Nulled(note="n", parent_id=parent.id)
        cascaded = m.Cascaded(note="c", parent_id=parent.id)
        ctx.session.add_all([nulled, cascaded])
        await ctx.session.flush()
    async with context(actor=SYSTEM, org=None):
        await (await m.Parent.find_or_fail(parent.id)).force_delete()
    assert await _row(m.Parent, parent.id) is None
    kept = await _row(m.Nulled, nulled.id)
    assert kept is not None and kept["parent_id"] is None
    assert await _row(m.Cascaded, cascaded.id) is None


async def test_force_delete_of_a_soft_deleted_parent_fires_the_rules_too(m: Shapes) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        parent = m.Parent(name="p")
        ctx.session.add(parent)
        await ctx.session.flush()
        nulled = m.Nulled(note="n", parent_id=parent.id)
        cascaded = m.Cascaded(note="c", parent_id=parent.id)
        ctx.session.add_all([nulled, cascaded])
        await ctx.session.flush()
    async with context(actor=SYSTEM, org=None):
        await (await m.Parent.find_or_fail(parent.id)).soft_delete()
    async with context(actor=SYSTEM, org=None):
        await (await m.Parent.query().with_deleted().first_or_fail()).force_delete()
    assert await _row(m.Parent, parent.id) is None
    assert (await _row(m.Nulled, nulled.id))["parent_id"] is None
    assert await _row(m.Cascaded, cascaded.id) is None


async def test_force_delete_hard_deletes_a_soft_deletable_cascade_child(m: Shapes) -> None:
    """The cascade is a hard delete of the child: the child is not soft-deleted, even though it is a SoftDelete
    model. The documentation has to say so."""
    async with context(actor=SYSTEM, org=None) as ctx:
        parent = m.Parent(name="p")
        ctx.session.add(parent)
        await ctx.session.flush()
        child = m.SoftChild(note="s", parent_id=parent.id)
        ctx.session.add(child)
        await ctx.session.flush()
    async with context(actor=SYSTEM, org=None):
        await (await m.Parent.find_or_fail(parent.id)).force_delete()
    assert await _row(m.SoftChild, child.id) is None


async def test_force_delete_is_refused_by_a_restrict_child(database: Database, m: Shapes) -> None:
    if database.engine.dialect.name == "sqlite":
        pytest.skip("SQLite in Bast does not enforce foreign keys")
    ids = await _children(m)
    with pytest.raises(InvalidInput, match="still referenced"):
        async with context(actor=SYSTEM, org=None):
            await (await m.Parent.find_or_fail(ids["parent"])).force_delete()
    assert await _row(m.Parent, ids["parent"]) is not None


async def test_a_cascade_from_the_built_in_user_keeps_its_rows_when_the_user_is_soft_deleted(m: Shapes) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        user = User(email="ada@example.test", password_hash="x", name="Ada")
        ctx.session.add(user)
        await ctx.session.flush()
        note = m.UserNote(note="n", owner_id=user.id)
        ctx.session.add(note)
        await ctx.session.flush()
    async with context(actor=SYSTEM, org=None):
        await (await User.find_or_fail(user.id)).soft_delete()
    assert (await _row(User, user.id))["is_deleted"] is True
    kept = await _row(m.UserNote, note.id)
    assert kept is not None and kept["owner_id"] == user.id
