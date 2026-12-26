"""The built-in models soft-delete (17tnw2bu95x): `User`, `Organization` and `Membership` inherit `SoftDelete`,
`DELETE_MODE` defaults to `bast.settings.DEFAULT_DELETE_MODE`, a model's `_bast_soft_deleted`/`_bast_restored` run
when its `is_deleted` flips, and registration counts a soft-deleted user's email and organization's slug as taken.

Tests that need a mode set it; the default is only ever read from the constant, so changing it is one line.
"""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from bast import Model, SoftDelete, field
from bast._context import Context, context, current_context, system
from bast.actions import spec_for
from bast.auth import User
from bast.auth.actions import EMAIL_TAKEN, Register
from bast.database import Database
from bast.errors import InvalidInput, NotFound, TransactionRolledBack
from bast.models import registry
from bast.models.soft_delete import is_soft_delete
from bast.organizations import Membership, Organization
from bast.pipeline import run_action
from bast.settings import DEFAULT_DELETE_MODE, Settings
from bast.testing.database import check_safe_to_empty, test_database_url
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

SYSTEM = system("test")
PASSWORD = "correct horse battery staple"
TABLES = ("users", "organizations", "memberships")
_A_USER = {"email": "a@x.io", "password_hash": "x", "name": "A", "is_active": True}


async def _register(email: str, organization_name: str = "Acme Corp") -> dict[str, Any]:
    payload = {"email": email, "password": PASSWORD, "name": "Owner", "organization_name": organization_name}
    return await run_action(spec_for(Register), payload, actor=SYSTEM, organization_id=None, via="internal")


async def _seeded() -> tuple[int, int, int]:
    """A user, an organization and the user's membership in it: their ids. Nothing else references the user."""
    async with context(actor=SYSTEM, org=None):
        user = User(email="ada@example.test", password_hash="x", name="Ada")
        await user.save()
        organization = Organization(name="Acme", slug="acme")
        await organization.save()
        membership = Membership(user_id=user.id, organization_id=organization.id, role="owner")
        await membership.save()
        return user.id, organization.id, membership.id


# --- the models and the default ------------------------------------------------------------------------------


def test_user_organization_membership_are_soft_delete_models() -> None:
    for model in (User, Organization, Membership):
        assert is_soft_delete(model), model
        column = model.__table__.c.is_deleted
        assert not column.nullable
        assert column.server_default is not None and str(column.server_default.arg) == "0"
    # Membership's own server default is merged with the mixin's, not replaced by it.
    status = Membership.__table__.c.status
    assert status.server_default is not None and str(status.server_default.arg) == "active"


def test_default_delete_mode_is_the_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DELETE_MODE", raising=False)
    assert DEFAULT_DELETE_MODE in ("soft", "hard")
    assert Settings.model_fields["delete_mode"].default == DEFAULT_DELETE_MODE
    assert Settings().delete_mode == DEFAULT_DELETE_MODE


# --- the flip hooks ------------------------------------------------------------------------------------------


@pytest.fixture
def hooked() -> Iterator[tuple[type[Any], list[tuple[str, int, bool, bool]]]]:
    """A soft-delete model whose hooks record (hook, id, the flag the row holds in the database, same context)."""
    calls: list[tuple[str, int, bool, bool]] = []

    async def _seen(name: str, obj: Any, ctx: Context) -> None:
        table = type(obj).__table__
        flag = await ctx.session.scalar(sa.select(table.c.is_deleted).where(table.c.id == obj.id))
        calls.append((name, obj.id, bool(flag), ctx is current_context()))

    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class HookedThing(SoftDelete):
            name: str = field(max_length=20)

            class Meta:
                global_model = True

            async def _bast_soft_deleted(self, ctx: Context) -> None:
                await _seen("soft_deleted", self, ctx)

            async def _bast_restored(self, ctx: Context) -> None:
                await _seen("restored", self, ctx)

        registry.configure(features=frozenset(ALL_FEATURES))
        yield HookedThing, calls


async def test_hooks_run_on_flip_through_methods_and_save_and_not_on_repeat(
    hooked: tuple[type[Any], list[tuple[str, int, bool, bool]]], database: Database
) -> None:
    model, calls = hooked
    async with context(actor=SYSTEM, org=None):
        thing = model(name="a")
        await thing.save()
        born_deleted = model(name="b", is_deleted=True)
        await born_deleted.save()  # a new row saved deleted is no flip
        assert calls == []

        await thing.soft_delete()
        await thing.soft_delete()  # a repeat: nothing
        assert calls == [("soft_deleted", thing.id, True, True)]  # after the flush, in the same transaction

        await thing.restore()
        await thing.restore()
        assert calls[1:] == [("restored", thing.id, False, True)]

        thing.is_deleted = True  # through save() itself
        await thing.save()
        thing.name = "c"
        await thing.save()  # a change to a row that stays deleted: no flip
        thing.is_deleted = False
        await thing.save()
        assert calls[2:] == [("soft_deleted", thing.id, True, True), ("restored", thing.id, False, True)]

        await thing.force_delete()  # a hard delete is not a flip
    assert len(calls) == 4


@pytest.fixture
def failing() -> Iterator[tuple[type[Any], type[Any], type[Any]]]:
    """A soft-delete model whose `_bast_soft_deleted` writes a `HookNote` row, changes another record, then
    raises; and `WritingHook`, whose hook writes a note and succeeds. Declared before `database`, so their tables are
    created and dropped with the rest."""
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class HookNote(SoftDelete):
            text: str = field(max_length=20)

            class Meta:
                global_model = True

        class FailingHook(SoftDelete):
            name: str = field(max_length=20)

            class Meta:
                global_model = True

            async def _bast_soft_deleted(self, ctx: Context) -> None:
                await HookNote(text="written by the hook").save()
                other = await type(self).where(name="other").first()
                assert other is not None
                other.name = "changed"
                await other.save()
                raise InvalidInput("refused by the hook")

        class WritingHook(SoftDelete):
            name: str = field(max_length=20)

            class Meta:
                global_model = True

            async def _bast_soft_deleted(self, ctx: Context) -> None:
                await HookNote(text="written by the hook").save()

        registry.configure(features=frozenset(ALL_FEATURES))
        yield FailingHook, HookNote, WritingHook


async def _failing_world(model: type[Any]) -> int:
    async with context(actor=SYSTEM, org=None):
        thing = model(name="a")
        await thing.save()
        await model(name="other").save()
        return thing.id


async def _left_behind(model: type[Any], note: type[Any], thing_id: int) -> tuple[bool, list[str], list[str]]:
    async with context(actor=SYSTEM, org=None):
        flag = (await model.with_deleted().where(id=thing_id).first()).is_deleted
        names = sorted(r.name for r in await model.with_deleted().get())
        notes = [r.text for r in await note.with_deleted().get()]
    return flag, names, notes


async def test_a_failing_hook_fails_the_save_with_it(
    failing: tuple[type[Any], type[Any], type[Any]], database: Database
) -> None:
    model, note, _ = failing
    thing_id = await _failing_world(model)
    with pytest.raises(InvalidInput, match="refused by the hook"):
        async with context(actor=SYSTEM, org=None):
            await (await model.find_or_fail(thing_id)).soft_delete()
    assert await _left_behind(model, note, thing_id) == (False, ["a", "other"], [])


@pytest.mark.parametrize("how", ["soft_delete", "save"])
async def test_a_caught_hook_failure_leaves_nothing_behind_to_commit(
    failing: tuple[type[Any], type[Any], type[Any]], database: Database, how: str
) -> None:
    """The flip and the hook are one savepoint: a caller that catches the hook's error commits neither the flag
    nor anything the hook wrote, and the record in memory says live again. Earlier work in the context stays."""
    model, note, _ = failing
    thing_id = await _failing_world(model)
    async with context(actor=SYSTEM, org=None):
        await model(name="kept").save()  # written before, in the same context: committed
        thing = await model.find_or_fail(thing_id)
        thing.name = "renamed"  # part of the refused save: taken back with it
        try:
            if how == "soft_delete":
                await thing.soft_delete()
            else:
                thing.is_deleted = True
                await thing.save()
        except InvalidInput:
            pass
        assert thing.is_deleted is False and thing.name == "a"
    assert await _left_behind(model, note, thing_id) == (False, ["a", "kept", "other"], [])


async def test_a_caught_hook_failure_takes_back_a_hand_set_flag_on_an_expired_attribute(
    failing: tuple[type[Any], type[Any], type[Any]], database: Database
) -> None:
    """A flag set by hand on an expired attribute has no saved value in memory: it is read, so the flip still
    goes inside the savepoint and is taken back with the hook."""
    model, note, _ = failing
    thing_id = await _failing_world(model)
    async with context(actor=SYSTEM, org=None) as ctx:
        thing = await model.find_or_fail(thing_id)
        ctx.session.expire(thing, ["is_deleted"])
        thing.is_deleted = True
        try:
            await thing.save()
        except InvalidInput:
            pass
        assert thing.is_deleted is False
    assert await _left_behind(model, note, thing_id) == (False, ["a", "other"], [])


@pytest.fixture
def failing_child() -> Iterator[tuple[type[Any], type[Any]]]:
    """A soft-delete model with a belongs-to `parent` whose `_bast_soft_deleted` raises for a row named "refuse"."""
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class HookParent(Model):
            name: str = field(max_length=20)

            class Meta:
                global_model = True

        class FailingChild(SoftDelete):
            name: str = field(max_length=20)
            parent: HookParent | None = field(on_delete="set_null")

            class Meta:
                global_model = True

            async def _bast_soft_deleted(self, ctx: Context) -> None:
                if self.name == "refuse":
                    raise InvalidInput("refused by the hook")

        registry.configure(features=frozenset(ALL_FEATURES))
        yield HookParent, FailingChild


async def test_a_caught_hook_failure_takes_back_a_belongs_to_assigned_in_the_same_save(
    failing_child: tuple[type[Any], type[Any]], database: Database
) -> None:
    """A belongs-to assigned on the refused save is part of it, as a column is: starting the savepoint must not
    flush it outside, so a caller that catches the hook's error commits the old reference."""
    parent_model, model = failing_child
    async with context(actor=SYSTEM, org=None):
        first, second = parent_model(name="p1"), parent_model(name="p2")
        await first.save()
        await second.save()
        child = model(name="refuse", parent_id=first.id)
        await child.save()
        child_id, first_id, second_id = child.id, first.id, second.id
    async with context(actor=SYSTEM, org=None):
        child = await model.find_or_fail(child_id)
        child.parent = await parent_model.find_or_fail(second_id)
        try:
            await child.soft_delete()
        except InvalidInput:
            pass
        assert child.parent_id == first_id
    async with context(actor=SYSTEM, org=None):
        stored = await model.with_deleted().where(id=child_id).first()
        assert (stored.parent_id, stored.is_deleted) == (first_id, False)


async def test_a_hooked_flip_saves_a_belongs_to_assigned_in_the_same_save(
    failing_child: tuple[type[Any], type[Any]], database: Database
) -> None:
    """The held belongs-to is put back inside the savepoint: a hook that succeeds saves it with the flip."""
    parent_model, model = failing_child
    async with context(actor=SYSTEM, org=None):
        first, second = parent_model(name="p1"), parent_model(name="p2")
        await first.save()
        await second.save()
        child = model(name="kept", parent_id=first.id)
        await child.save()
        child_id, second_id = child.id, second.id
    async with context(actor=SYSTEM, org=None):
        child = await model.find_or_fail(child_id)
        child.parent = await parent_model.find_or_fail(second_id)
        await child.soft_delete()
        assert child.parent_id == second_id
    async with context(actor=SYSTEM, org=None):
        stored = await model.with_deleted().where(id=child_id).first()
        assert (stored.parent_id, stored.is_deleted) == (second_id, True)


@pytest.fixture
def refusing() -> Iterator[tuple[type[Any], type[Any]]]:
    """Two soft-delete models with a unique `code`: `RefusedHook`'s `_bast_soft_deleted` writes a duplicate code,
    `RefusedPlain` has no hook (its duplicate is written by a plain save)."""
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class RefusedHook(SoftDelete):
            code: str = field(unique=True, max_length=20)

            class Meta:
                global_model = True

            async def _bast_soft_deleted(self, ctx: Context) -> None:
                await type(self)(code="taken").save()

        class RefusedPlain(SoftDelete):
            code: str = field(unique=True, max_length=20)

            class Meta:
                global_model = True

        registry.configure(features=frozenset(ALL_FEATURES))
        yield RefusedHook, RefusedPlain


@pytest.mark.filterwarnings("ignore:Session's state has been changed on a non-active transaction")  # the write after
@pytest.mark.parametrize("hooked", [True, False], ids=["in-the-hook-savepoint", "plain-save"])
async def test_a_refused_row_fails_the_context_as_a_whole_with_or_without_a_hook(
    refusing: tuple[type[Any], type[Any]], database: Database, hooked: bool
) -> None:
    """A row the database refuses fails the save with InvalidInput and the context as a whole, whether or not it was
    written inside a hook's savepoint: a caller that catches the error cannot go on writing, and nothing of the
    context is committed, work before the refusal included."""
    model = refusing[0] if hooked else refusing[1]
    async with context(actor=SYSTEM, org=None):
        await model(code="taken").save()
        thing = model(code="a")
        await thing.save()
        thing_id = thing.id
    with pytest.raises(TransactionRolledBack):
        async with context(actor=SYSTEM, org=None):
            await model(code="before").save()
            try:
                if hooked:
                    await (await model.find_or_fail(thing_id)).soft_delete()
                else:
                    await model(code="taken").save()
            except InvalidInput:
                pass
            await model(code="after").save()
    async with context(actor=SYSTEM, org=None):
        assert sorted((r.code, r.is_deleted) for r in await model.with_deleted().get()) == [("a", False), ("taken", False)]


async def test_a_hook_that_catches_a_refusal_fails_the_save_and_the_context(database: Database) -> None:
    """The hook's savepoint was rolled back, the flip with it: the save cannot answer as if it had worked."""
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class CatchingHook(SoftDelete):
            code: str = field(unique=True, max_length=20)

            class Meta:
                global_model = True

            async def _bast_soft_deleted(self, ctx: Context) -> None:
                with pytest.raises(InvalidInput):
                    await type(self)(code="taken").save()

        registry.configure(features=frozenset(ALL_FEATURES))
        async with database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        async with context(actor=SYSTEM, org=None):
            await CatchingHook(code="taken").save()
            await CatchingHook(code="a").save()
        with pytest.raises(TransactionRolledBack):
            async with context(actor=SYSTEM, org=None) as ctx:
                await CatchingHook(code="before").save()
                thing = await CatchingHook.where(code="a").first_or_fail()
                with pytest.raises(TransactionRolledBack):
                    await thing.soft_delete()
                assert ctx.session.get_nested_transaction() is None
        async with context(actor=SYSTEM, org=None):
            assert {row.code for row in await CatchingHook.query().get()} == {"a", "taken"}
        async with database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)


@pytest.mark.parametrize("expired", [True, False], ids=["flag-on-an-expired-attribute", "loaded-flag"])
async def test_a_flip_of_a_vanished_row_is_not_found_and_fails_the_context(
    failing: tuple[type[Any], type[Any], type[Any]], database: Database, expired: bool
) -> None:
    """Saving a flip of a row deleted since it was loaded answers NotFound and fails the context, whether its saved
    flag had to be read first (set on an expired attribute) or not (the UPDATE matches nothing)."""
    model, _, _ = failing
    thing_id = await _failing_world(model)
    with pytest.raises(TransactionRolledBack):
        async with context(actor=SYSTEM, org=None) as ctx:
            thing = await model.find_or_fail(thing_id)
            table = model.__table__
            await ctx.session.execute(sa.delete(table).where(table.c.id == thing_id))
            if expired:
                ctx.session.expire(thing, ["is_deleted"])
            thing.is_deleted = True
            with pytest.raises(NotFound, match="no longer exists"):
                await thing.save()


async def test_a_context_failing_after_a_hooked_flip_rolls_back_the_flip_and_the_hooks_writes(
    failing: tuple[type[Any], type[Any], type[Any]], database: Database
) -> None:
    """The savepoint is inside the context's transaction on every database, SQLite included (whose driver sends no
    BEGIN until the first write): a later failure of the context takes back the flip and what the hook wrote."""
    _, note, model = failing
    async with context(actor=SYSTEM, org=None):
        thing = model(name="a")
        await thing.save()
        thing_id = thing.id
    with pytest.raises(RuntimeError, match="later"):
        async with context(actor=SYSTEM, org=None):
            await (await model.find_or_fail(thing_id)).soft_delete()  # a read, then the hooked flip
            raise RuntimeError("the context fails later")
    async with context(actor=SYSTEM, org=None):
        assert (await model.with_deleted().where(id=thing_id).first()).is_deleted is False
        assert await note.with_deleted().count() == 0


# --- uniqueness against soft-deleted rows --------------------------------------------------------------------


async def test_registering_with_a_soft_deleted_users_email_answers_email_taken(database: Database) -> None:
    user_id, _, _ = await _seeded()
    async with context(actor=SYSTEM, org=None):
        await (await User.find_or_fail(user_id)).soft_delete()
    with pytest.raises(InvalidInput) as refused:
        await _register("Ada@example.test")
    assert str(refused.value) == EMAIL_TAKEN
    assert refused.value.details == {"email": [{"code": "already_registered", "message": "Already registered"}]}


async def test_a_registration_losing_the_race_for_an_email_answers_email_taken(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another registration takes the address between the check and the insert: the unique key refuses the
    insert, and the answer is still `EMAIL_TAKEN`, not a generic conflict."""
    from bast.auth import actions

    original = actions.hash_new_password

    async def racing(password: str) -> str:
        session = current_context().session
        await session.execute(sa.insert(User.__table__).values(email="ada@example.test", password_hash="x", name="Ada"))
        return await original(password)

    monkeypatch.setattr(actions, "hash_new_password", racing)
    with pytest.raises(InvalidInput) as refused:
        await _register("ada@example.test")
    assert str(refused.value) == EMAIL_TAKEN
    assert refused.value.details == {"email": [{"code": "already_registered", "message": "Already registered"}]}
    assert refused.value.database is not None  # the refusal is still named, without its values


async def test_force_delete_frees_the_email(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        user = User(email="ada@example.test", password_hash="x", name="Ada")
        await user.save()
        await user.soft_delete()
        await user.force_delete()
    result = await _register("ada@example.test")
    assert "access_token" in result
    async with context(actor=SYSTEM, org=None):
        assert await User.with_deleted().where(email="ada@example.test").count() == 1


async def test_org_slug_of_a_soft_deleted_org_stays_taken(database: Database) -> None:
    from bast.testing.acting import _new_organization  # pyright: ignore[reportPrivateUsage]

    first = await _register("a@example.test", "Acme Corp")
    async with context(actor=SYSTEM, org=None):
        await (await Organization.find_or_fail(first["organization_id"])).soft_delete()
    second = await _register("b@example.test", "Acme Corp")
    async with context(actor=SYSTEM, org=None):
        assert (await Organization.find_or_fail(second["organization_id"])).slug == "acme-corp-2"
        await (await Organization.find_or_fail(second["organization_id"])).soft_delete()
        assert (await _new_organization("Acme Corp")).slug == "acme-corp-3"  # the test client's helper too


# --- restore -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("which", [0, 1, 2], ids=["user", "organization", "membership"])
async def test_restore_works_for_user_org_membership(database: Database, which: int) -> None:
    model: Any = (User, Organization, Membership)[which]
    record_id = (await _seeded())[which]
    async with context(actor=SYSTEM, org=None):
        await (await model.find_or_fail(record_id)).soft_delete()
    async with context(actor=SYSTEM, org=None):
        assert await model.find(record_id) is None
        assert [r.id for r in await model.only_deleted().get()] == [record_id]
        await (await model.with_deleted().where(id=record_id).first()).restore()
    async with context(actor=SYSTEM, org=None):
        assert (await model.find_or_fail(record_id)).is_deleted is False


# --- the migration -------------------------------------------------------------------------------------------


def _on_database(url: str, work: Any) -> Any:
    async def go() -> Any:
        engine = create_async_engine(url, poolclass=pool.NullPool)
        try:
            async with engine.begin() as conn:
                return await conn.run_sync(work)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _drop_everything(conn: Connection) -> None:
    metadata = sa.MetaData()
    metadata.reflect(conn)
    metadata.drop_all(conn)


def test_migration_adds_is_deleted_to_the_three_tables_and_second_autogenerate_is_empty(tmp_path: Path) -> None:
    """Autogenerate against a database from before the mixin adds `is_deleted` to users, organizations and
    memberships, NOT NULL with a false default, so existing rows come out live; a second autogenerate is empty.
    Runs on `TEST_DATABASE_URL` when it is set, else SQLite."""
    from alembic.autogenerate import produce_migrations
    from alembic.migration import MigrationContext
    from alembic.operations import Operations, ops

    from bast.models.migrate import compare_type, render_item

    registry.configure(features=frozenset(ALL_FEATURES))
    metadata = registry.metadata
    # The worker's own database under xdist: tests/conftest.py's `pytest_configure` rewrites TEST_DATABASE_URL in
    # each worker before any test runs, and `test_database_url` reads it when called.
    url = test_database_url(tmp_path)
    check_safe_to_empty(url, allowed_root=tmp_path)

    def configure(conn: Connection) -> MigrationContext:
        return MigrationContext.configure(
            conn, opts={"render_item": render_item, "compare_type": compare_type, "target_metadata": metadata}
        )

    def work(conn: Connection) -> tuple[dict[str, list[Any]], list[Any], list[Any]]:
        _drop_everything(conn)
        metadata.create_all(conn)
        before = Operations(configure(conn))
        for table in TABLES:  # the tables as they were before the mixin
            if conn.dialect.name == "mssql":
                before.drop_column(table, "is_deleted", mssql_drop_default=True)
            else:
                conn.execute(sa.text(f"ALTER TABLE {table} DROP COLUMN is_deleted"))
        tables = metadata.tables
        now = sa.func.current_timestamp()
        for table, values in (("organizations", {"name": "A", "slug": "a"}), ("users", _A_USER)):
            # Core, with the columns of the old table only: the mapped table would send `is_deleted`.
            old = sa.table(table, *(sa.column(name) for name in (*values, "created_at", "updated_at")))
            conn.execute(old.insert().values(**values, created_at=now, updated_at=now))
        user_id = conn.execute(sa.select(tables["users"].c.id)).scalar_one()
        org_id = conn.execute(sa.select(tables["organizations"].c.id)).scalar_one()
        conn.execute(
            sa.text("INSERT INTO memberships (user_id, organization_id, role) VALUES (:u, :o, 'member')"),
            {"u": user_id, "o": org_id},
        )
        migration = configure(conn)
        upgrade = produce_migrations(migration, metadata).upgrade_ops
        assert upgrade is not None
        added: dict[str, list[Any]] = {}
        for table_ops in upgrade.ops:
            if isinstance(table_ops, ops.ModifyTableOps):
                for op in table_ops.ops:
                    if isinstance(op, ops.AddColumnOp):
                        added.setdefault(op.table_name, []).append(op.column)
        operations = Operations(migration)
        for table, columns in added.items():
            for column in columns:
                operations.add_column(table, column)
        flags = [conn.execute(sa.select(tables[t].c.is_deleted)).scalars().all() for t in TABLES]
        # Bast's autogenerate does not compare server defaults (`compare_server_default` is off), so an empty second
        # run does not prove the default; the existing rows coming out live (`flags`) does.
        again = produce_migrations(configure(conn), metadata).upgrade_ops
        assert again is not None
        _drop_everything(conn)
        return {t: [c.name for c in cs] for t, cs in added.items()}, flags, again.ops

    added, flags, second = _on_database(url, work)
    assert added == {table: ["is_deleted"] for table in TABLES}
    assert all(not flag for rows in flags for flag in rows) and all(len(rows) == 1 for rows in flags)
    assert second == []
