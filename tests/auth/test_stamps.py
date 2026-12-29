"""`CreatedBy` and `UserStamps` (17tnw2bu95x, G38 part 2, Task 4): who created a row and who last changed it.

- A new row's unset stamps take the acting user's id; a save with real changes moves `updated_by`; a save with none
  writes nothing and keeps it. A soft delete and a restore are saves, so they move it too.
- Only a user actor with an id of digits is recorded: a system actor, an API key, an agent, an anonymous caller and
  a session without a context store NULL.
- App code that sets a stamp itself keeps its value: `created_by` on a new row, `updated_by` on the save it sets it.
- Hard-deleting the user nulls the stamps (`on_delete="set_null"`); soft-deleting the user leaves them.
- A stamp of the wrong shape, or a stamp name with no field, is refused when the class is defined.

On the test database (SQLite file, or `TEST_DATABASE_URL`).
"""

from collections.abc import AsyncIterator, Iterator
from typing import Any, ClassVar

import pytest
import sqlalchemy as sa

from bast import HasMany, Model, SoftDelete, field
from bast._context import Actor, Context, context, system
from bast.auth import CreatedBy, User, UserStamps
from bast.database import Database
from bast.errors import ConfigurationError, RelationNotLoaded
from bast.models import registry
from bast.organizations.models import Organization
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

ALL = frozenset(ALL_FEATURES)
SYSTEM = system("t")


class Shapes:
    """A global and a tenant model with both stamps, one with `created_by` only, and a soft-delete model whose
    soft-delete hook writes another stamped row."""

    def __init__(self) -> None:
        class StNote(UserStamps):
            text: str

            class Meta:
                global_model = True

        class StTask(UserStamps):
            text: str

        class StCreatedOnly(CreatedBy):
            text: str

            class Meta:
                global_model = True

        class StItem(SoftDelete, UserStamps):
            text: str
            is_test: bool = False

            class Meta:
                global_model = True

            async def _bast_soft_deleted(self, ctx: Context) -> None:
                await StNote(text=f"deleted {self.text}").save()

        class StBoard(UserStamps):
            text: str
            cards: HasMany["StCard"]

            class Meta:
                global_model = True

        class StCard(Model):
            text: str
            board: StBoard

            class Meta:
                global_model = True

        registry.configure(features=ALL)
        self.Note, self.Task, self.CreatedOnly, self.Item = StNote, StTask, StCreatedOnly, StItem
        self.Board, self.Card = StBoard, StCard
        self.all: list[type[Model]] = [StNote, StTask, StCreatedOnly, StItem, StBoard, StCard]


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


async def _user(email: str) -> int:
    async with context(actor=SYSTEM, org=None):
        user = User(email=email, password_hash="x", name=email)
        await user.save()
        return user.id


def _as(user_id: int, org: int | None = None) -> Any:
    return context(actor=Actor(type="user", id=str(user_id)), org=org)


async def _row(model: type[Model], id_: int) -> Any:
    """The row's columns straight from the database (no soft-delete filter), None when the row is gone."""
    async with context(actor=SYSTEM, org=None) as ctx:
        result = await ctx.session.execute(sa.select(model.__table__).where(model.__table__.c.id == id_))
        return result.mappings().first()


def _stamps(row: Any) -> tuple[Any, Any]:
    return row["created_by_id"], row["updated_by_id"]


async def test_create_stamps_both_and_update_moves_updated_by(m: Shapes) -> None:
    ada, bob = await _user("ada@example.test"), await _user("bob@example.test")
    async with _as(ada):
        note = m.Note(text="a")
        await note.save()
        assert (note.created_by_id, note.updated_by_id) == (ada, ada)  # pyright: ignore[reportAttributeAccessIssue]
    assert _stamps(await _row(m.Note, note.id)) == (ada, ada)
    async with _as(bob):
        again = await m.Note.find_or_fail(note.id)
        again.text = "b"  # pyright: ignore[reportAttributeAccessIssue]
        await again.save()
    assert _stamps(await _row(m.Note, note.id)) == (ada, bob)


async def test_save_with_no_changes_keeps_updated_by(m: Shapes) -> None:
    ada, bob = await _user("ada@example.test"), await _user("bob@example.test")
    async with _as(ada):
        note = m.Note(text="a")
        await note.save()
    statements: list[str] = []
    async with _as(bob) as ctx:
        again = await m.Note.find_or_fail(note.id)
        again.text = "a"  # the same value: no change
        engine = ctx.session.bind
        sync_engine = getattr(engine, "sync_engine", engine)

        def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
            if statement.lstrip().upper().startswith("UPDATE"):
                statements.append(statement)

        sa.event.listen(sync_engine, "before_cursor_execute", record)
        try:
            await again.save()
            await again.save()
        finally:
            sa.event.remove(sync_engine, "before_cursor_execute", record)
    assert statements == []
    assert _stamps(await _row(m.Note, note.id)) == (ada, ada)


async def test_soft_delete_and_restore_move_updated_by(m: Shapes) -> None:
    ada, bob, cy = [await _user(f"{n}@example.test") for n in ("ada", "bob", "cy")]
    async with _as(ada):
        item = m.Item(text="i")
        await item.save()
    async with _as(bob):
        await (await m.Item.find_or_fail(item.id)).soft_delete()
    row = await _row(m.Item, item.id)
    assert row["is_deleted"] is True and _stamps(row) == (ada, bob)
    async with _as(cy):
        found = await m.Item.with_deleted().where(id=item.id).first_or_fail()
        await found.restore()
        await found.restore()  # live already: nothing written
    row = await _row(m.Item, item.id)
    assert row["is_deleted"] is False and _stamps(row) == (ada, cy)


async def test_the_soft_delete_hook_and_its_writes_are_stamped(m: Shapes) -> None:
    """The flip goes through the hook's savepoint (`_flush_with_hook`): the row and what the hook writes are both
    stamped, and an unsaved change to another column goes with the flip."""
    ada, bob = await _user("ada@example.test"), await _user("bob@example.test")
    async with _as(ada):
        item = m.Item(text="i")
        await item.save()
    async with _as(bob):
        found = await m.Item.find_or_fail(item.id)
        found.text = "renamed"  # pyright: ignore[reportAttributeAccessIssue]
        await found.soft_delete()
    row = await _row(m.Item, item.id)
    assert (row["text"], row["is_deleted"], _stamps(row)) == ("renamed", True, (ada, bob))
    async with context(actor=SYSTEM, org=None) as ctx:
        written = (await ctx.session.execute(sa.select(m.Note.__table__))).mappings().all()
    assert [(r["text"], _stamps(r)) for r in written] == [("deleted renamed", (bob, bob))]


@pytest.mark.parametrize(
    "actor",
    [
        system("seed"),
        Actor(type="api_key", id="7"),
        Actor(type="agent", id="7"),
        Actor(type="anonymous", id=None),
        Actor(type="user", id="ada"),
        Actor(type="user", id="١"),  # an Arabic-Indic digit: not an id of ASCII digits
        Actor(type="user", id=str(2**63)),  # too large for a key column
    ],
    ids=["system", "api_key", "agent", "anonymous", "user-not-digits", "user-unicode-digit", "user-too-large"],
)
async def test_system_api_key_and_anonymous_actors_stamp_null(m: Shapes, actor: Actor) -> None:
    ada = await _user("ada@example.test")
    async with _as(ada):
        note = m.Note(text="a")
        await note.save()
    async with context(actor=actor, org=None):
        fresh = m.Note(text="b")
        await fresh.save()
        old = await m.Note.find_or_fail(note.id)
        old.text = "c"  # pyright: ignore[reportAttributeAccessIssue]
        await old.save()
    assert _stamps(await _row(m.Note, fresh.id)) == (None, None)
    assert _stamps(await _row(m.Note, note.id)) == (ada, None)  # the last change was not a user's


async def test_a_session_without_a_context_stamps_null(m: Shapes, database: Database) -> None:
    async with database.session() as session, session.begin():
        note = m.Note(text="a")
        session.add(note)
        await session.flush()
        note_id = note.id
    assert _stamps(await _row(m.Note, note_id)) == (None, None)


async def test_app_code_created_by_is_kept(m: Shapes) -> None:
    ada, bob = await _user("ada@example.test"), await _user("bob@example.test")
    async with _as(bob):
        by_id = m.Note(text="by id", created_by_id=ada)
        await by_id.save()
        ada_user = await User.find_or_fail(ada)
        by_record = m.Note(text="by record", created_by=ada_user)
        await by_record.save()
    assert _stamps(await _row(m.Note, by_id.id)) == (ada, bob)
    assert _stamps(await _row(m.Note, by_record.id)) == (ada, bob)


async def test_app_code_updated_by_is_kept(m: Shapes) -> None:
    """The documented choice: a save on which app code sets `updated_by` itself keeps that value; the next save
    without it moves the stamp again."""
    ada, bob = await _user("ada@example.test"), await _user("bob@example.test")
    async with _as(ada):
        note = m.Note(text="a", updated_by_id=bob)
        await note.save()
    assert _stamps(await _row(m.Note, note.id)) == (ada, bob)
    async with _as(bob):
        again = await m.Note.find_or_fail(note.id)
        again.text = "b"  # pyright: ignore[reportAttributeAccessIssue]
        again.updated_by_id = ada  # pyright: ignore[reportAttributeAccessIssue]
        await again.save()
    assert _stamps(await _row(m.Note, note.id)) == (ada, ada)
    async with _as(bob):
        again = await m.Note.find_or_fail(note.id)
        again.text = "c"  # pyright: ignore[reportAttributeAccessIssue]
        await again.save()
    assert _stamps(await _row(m.Note, note.id)) == (ada, bob)


async def test_created_by_alone_stamps_only_created_by(m: Shapes) -> None:
    assert "updated_by_id" not in m.CreatedOnly.__table__.c
    assert m.CreatedOnly.__bast__.stamps == frozenset({"created_by"})
    ada, bob = await _user("ada@example.test"), await _user("bob@example.test")
    async with _as(ada):
        row = m.CreatedOnly(text="a")
        await row.save()
    async with _as(bob):
        again = await m.CreatedOnly.find_or_fail(row.id)
        again.text = "b"  # pyright: ignore[reportAttributeAccessIssue]
        await again.save()
    saved = await _row(m.CreatedOnly, row.id)
    assert (saved["text"], saved["created_by_id"]) == ("b", ada)


async def test_stamps_on_global_and_tenant_models(m: Shapes) -> None:
    assert m.Note.__bast__.stamps == m.Task.__bast__.stamps == frozenset({"created_by", "updated_by"})
    assert m.Task.__bast__.tenant and not m.Note.__bast__.tenant
    ada, bob = await _user("ada@example.test"), await _user("bob@example.test")
    async with context(actor=SYSTEM, org=None):
        acme = Organization(name="Acme", slug="acme")
        await acme.save()
    async with _as(ada, acme.id):
        task = m.Task(text="t")
        note = m.Note(text="n")
        await task.save()
        await note.save()
    async with _as(bob, acme.id):
        again = await m.Task.find_or_fail(task.id)
        again.text = "u"  # pyright: ignore[reportAttributeAccessIssue]
        await again.save()
    assert _stamps(await _row(m.Task, task.id)) == (ada, bob)
    assert _stamps(await _row(m.Note, note.id)) == (ada, ada)


async def test_hard_deleting_the_user_nulls_the_stamps(m: Shapes) -> None:
    ada, bob = await _user("ada@example.test"), await _user("bob@example.test")
    async with _as(ada):
        note = m.Note(text="a")
        await note.save()
    async with _as(bob):
        again = await m.Note.find_or_fail(note.id)
        again.text = "b"  # pyright: ignore[reportAttributeAccessIssue]
        await again.save()
    async with context(actor=SYSTEM, org=None):
        await (await User.find_or_fail(ada)).force_delete()
    assert _stamps(await _row(m.Note, note.id)) == (None, bob)
    async with context(actor=SYSTEM, org=None):
        await (await User.find_or_fail(bob)).force_delete()
    assert _stamps(await _row(m.Note, note.id)) == (None, None)


async def test_soft_deleting_the_user_keeps_the_stamps(m: Shapes) -> None:
    ada = await _user("ada@example.test")
    async with _as(ada):
        note = m.Note(text="a")
        await note.save()
    async with context(actor=SYSTEM, org=None):
        await (await User.find_or_fail(ada)).soft_delete()
    assert _stamps(await _row(m.Note, note.id)) == (ada, ada)


def test_the_mixins_declare_their_stamps(models: Shapes) -> None:
    assert CreatedBy.__bast_stamps__ == frozenset({"created_by"})
    assert UserStamps.__bast_stamps__ == frozenset({"created_by", "updated_by"})
    created = m_relation(models.Note, "created_by")
    assert (created.kind, created.nullable, created.on_delete, created.target_name) == (
        "belongs_to", True, "set_null", "User"
    )


def m_relation(model: type[Model], name: str) -> Any:
    return model.__bast__.relations[name]


@pytest.mark.parametrize(
    ("declare", "match"),
    [
        ("required", r"BrRequired\.created_by"),
        ("no_rule", r"BrNoRule\.updated_by"),
        ("cascade", r"BrCascade\.created_by"),
        ("plain", r"BrPlain\.created_by"),
        ("other_target", r"BrOther\.created_by"),
    ],
)
def test_a_broken_stamp_override_is_refused(declare: str, match: str) -> None:
    """Overriding a mixin's stamp with another shape is refused when the class is defined."""
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(ConfigurationError, match=match):
            if declare == "required":

                class BrRequired(UserStamps):
                    created_by: User  # pyright: ignore[reportIncompatibleVariableOverride]

            elif declare == "no_rule":

                class BrNoRule(UserStamps):
                    updated_by: User | None  # pyright: ignore[reportIncompatibleVariableOverride]

            elif declare == "cascade":

                class BrCascade(CreatedBy):
                    created_by: User | None = field(on_delete="cascade")

            elif declare == "plain":

                class BrPlain(CreatedBy):
                    created_by: int | None = None  # pyright: ignore[reportIncompatibleVariableOverride]

            else:

                class BrTarget(Model):
                    name: str

                class BrOther(CreatedBy):
                    created_by: BrTarget | None = field(on_delete="set_null")  # pyright: ignore[reportIncompatibleVariableOverride]


@pytest.mark.parametrize(
    ("declare", "match"),
    [
        ("required", r"BsRequired\.created_by: a stamp must be a nullable belongs-to"),
        ("no_rule", r"BsNoRule\.created_by: a stamp must be a nullable belongs-to .*on_delete='set_null'"),
        ("cascade", r"BsCascade\.created_by: a stamp must be a nullable belongs-to .*on_delete='set_null'"),
        ("plain", r"BsPlain\.created_by: a stamp must be a nullable belongs-to"),
        ("other_target", r"BsOther\.created_by: a stamp must be a nullable belongs-to to Bast's built-in User"),
        ("undeclared", r"BsUndeclared\.approved_by: __bast_stamps__ names a stamp with no such field"),
    ],
)
def test_a_stamp_of_the_wrong_shape_is_refused(declare: str, match: str) -> None:
    """A model naming a stamp in `__bast_stamps__` itself gets the same shape check as the mixins' fields."""
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(ConfigurationError, match=match):
            if declare == "required":

                class BsRequired(Model):
                    __bast_stamps__: ClassVar[frozenset[str]] = frozenset({"created_by"})
                    created_by: User

            elif declare == "no_rule":

                class BsNoRule(Model):
                    __bast_stamps__: ClassVar[frozenset[str]] = frozenset({"created_by"})
                    created_by: User | None

            elif declare == "cascade":

                class BsCascade(Model):
                    __bast_stamps__: ClassVar[frozenset[str]] = frozenset({"created_by"})
                    created_by: User | None = field(on_delete="cascade")

            elif declare == "plain":

                class BsPlain(Model):
                    __bast_stamps__: ClassVar[frozenset[str]] = frozenset({"created_by"})
                    created_by: int | None = None

            elif declare == "other_target":

                class BsTarget(Model):
                    name: str

                class BsOther(Model):
                    __bast_stamps__: ClassVar[frozenset[str]] = frozenset({"created_by"})
                    created_by: BsTarget | None = field(on_delete="set_null")

            else:

                class BsUndeclared(UserStamps):
                    __bast_stamps__: ClassVar[frozenset[str]] = frozenset({"created_by", "updated_by", "approved_by"})


def test_a_well_shaped_stamp_of_its_own_is_accepted() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class BsOwn(Model):
            __bast_stamps__: ClassVar[frozenset[str]] = frozenset({"created_by"})
            created_by: User | None = field(on_delete="set_null")

        assert BsOwn.__bast__.stamps == frozenset({"created_by"})


def test_the_mixins_are_exported_from_bast_and_bast_auth() -> None:
    import bast
    import bast.auth

    assert bast.CreatedBy is bast.auth.CreatedBy is CreatedBy
    assert bast.UserStamps is bast.auth.UserStamps is UserStamps
    assert {"CreatedBy", "UserStamps"} <= set(bast.__all__) & set(bast.auth.__all__)


async def test_a_stamp_relation_given_none_on_a_new_row_counts_as_unset(m: Shapes) -> None:
    """`Note(created_by=None)` names no user, so the flush fills it, as for a stamp not given at all."""
    ada = await _user("ada@example.test")
    async with _as(ada):
        note = m.Note(text="a", created_by=None, updated_by=None)
        await note.save()
        assert (note.created_by_id, note.updated_by_id) == (ada, ada)  # pyright: ignore[reportAttributeAccessIssue]
    assert _stamps(await _row(m.Note, note.id)) == (ada, ada)


@pytest.mark.parametrize("bulk", [False, True])
async def test_a_loaded_stamp_record_is_kept_while_the_user_stays_the_same(m: Shapes, bulk: bool) -> None:
    ada, bob = await _user("ada@example.test"), await _user("bob@example.test")
    async with _as(ada):
        await m.Note(text="a").save()
    for user, kept in ((ada, True), (bob, False)):
        async with _as(user):
            note: Any = await m.Note.query().with_related("updated_by").first_or_fail()
            assert note.updated_by.id == ada
            if bulk:
                await m.Note.where(id=note.id).update(text=f"by {user}")
            else:
                note.text = f"by {user}"
                await note.save()
            assert note.updated_by_id == user
            if kept:
                assert note.updated_by.id == ada
            else:
                with pytest.raises(RelationNotLoaded):
                    note.updated_by  # noqa: B018


async def test_a_save_with_a_loaded_stamp_record_that_a_rollback_expired(m: Shapes) -> None:
    ada = await _user("ada@example.test")
    async with _as(ada):
        await m.Note(text="a").save()
    async with _as(ada) as ctx:
        note: Any = await m.Note.query().with_related("updated_by").first_or_fail()
        user = note.updated_by
        nested = await ctx.session.begin_nested()
        user.name = "rolled back"
        await user.save()
        await nested.rollback()
        note.text = "b"
        await note.save()
    assert _stamps(await _row(m.Note, note.id)) == (ada, ada)


async def test_a_held_stamp_record_is_not_left_stale(m: Shapes) -> None:
    """A saved row holding its `updated_by` record: the flush moves the stamp and drops the held record, so the
    record and the id never disagree."""
    ada, bob = await _user("ada@example.test"), await _user("bob@example.test")
    async with _as(ada):
        ada_user = await User.find_or_fail(ada)
        note = m.Note(text="a", updated_by=ada_user)
        await note.save()
    async with _as(bob) as ctx:
        ctx.session.add(note)
        note.text = "b"  # pyright: ignore[reportAttributeAccessIssue]
        await note.save()
        assert note.updated_by_id == bob  # pyright: ignore[reportAttributeAccessIssue]
        assert "updated_by" not in sa.inspect(note).dict
    assert _stamps(await _row(m.Note, note.id)) == (ada, bob)


def test_a_stamp_to_an_app_model_named_user_is_refused() -> None:
    """Bast's built-in `User` is matched by identity, never by name: in an app whose own model is called `User` (Bast's
    is set aside, as another app's would be), a stamp pointing at that model is refused."""
    builtin = registry.models["User"]
    with registry._registry_snapshot(keep=lambda model: model is not builtin):  # pyright: ignore[reportPrivateUsage]

        class User(Model):  # an app's own model, in another module than bast.auth.models
            name: str

            class Meta:
                table = "app_users"
                global_model = True

        with pytest.raises(ConfigurationError, match=r"BsLookalike\.created_by: a stamp must be .*Bast's built-in User"):

            class BsLookalike(Model):
                __bast_stamps__: ClassVar[frozenset[str]] = frozenset({"created_by"})
                created_by: User | None = field(on_delete="set_null")


def _relation_on_instance(record: Model, name: str) -> Any:
    """What the instance holds for relation `name`: the record or None it holds, or `UNLOADED` when it holds none
    (reading it then raises RelationNotLoaded): never a stale value."""

    try:
        return getattr(record, name)
    except RelationNotLoaded:
        return UNLOADED


UNLOADED = object()


async def test_sqlalchemy_internal_pin_a_user_fills_a_created_by_given_none(m: Shapes) -> None:
    """Pins `persistence._drop_held` (it edits `InstanceState.committed_state`, SQLAlchemy-internal): a new row given
    `created_by=None` and saved by a user names that user, by id and through the relation, on the same instance
    after the flush and on a fresh read."""
    ada = await _user("ada@example.test")
    async with _as(ada):
        note = m.Note(text="a", created_by=None)
        await note.save()
        assert note.created_by_id == ada  # pyright: ignore[reportAttributeAccessIssue]
        held = _relation_on_instance(note, "created_by")
        assert held is UNLOADED or held.id == ada  # never None, never stale
        assert (await note.related("created_by")).id == ada
    async with _as(ada):
        fresh = await m.Note.find_or_fail(note.id)
        assert fresh.created_by_id == ada  # pyright: ignore[reportAttributeAccessIssue]
        assert (await fresh.related("created_by")).id == ada
    assert _stamps(await _row(m.Note, note.id)) == (ada, ada)


@pytest.mark.parametrize("actor", [system("seed"), None], ids=["system", "no-context"])
async def test_sqlalchemy_internal_pin_no_user_keeps_a_created_by_given_none(
    m: Shapes, database: Database, actor: Actor | None
) -> None:
    """Pins `persistence._drop_held` the other way: with no user actor (a system one, or no context at all), a new row
    given `created_by=None` stays None, by id and through the relation, on the instance and on a fresh read."""
    if actor is None:
        async with database.session() as session, session.begin():
            note = m.Note(text="a", created_by=None)
            session.add(note)
            await session.flush()
            assert note.created_by_id is None  # pyright: ignore[reportAttributeAccessIssue]
            assert _relation_on_instance(note, "created_by") is None
    else:
        async with context(actor=actor, org=None):
            note = m.Note(text="a", created_by=None)
            await note.save()
            assert note.created_by_id is None  # pyright: ignore[reportAttributeAccessIssue]
            assert _relation_on_instance(note, "created_by") is None
            assert await note.related("created_by") is None
    async with context(actor=SYSTEM, org=None):
        fresh = await m.Note.find_or_fail(note.id)
        assert fresh.created_by_id is None  # pyright: ignore[reportAttributeAccessIssue]
        assert await fresh.related("created_by") is None
    assert _stamps(await _row(m.Note, note.id)) == (None, None)


async def test_none_set_by_app_code_on_a_saved_row_is_kept(m: Shapes) -> None:
    """The docstring's saved-row rule: `updated_by` set to None on a save is that save's value; `created_by` set to
    None clears it (the flush only fills a new row's)."""
    ada, bob = await _user("ada@example.test"), await _user("bob@example.test")
    async with _as(ada):
        note = m.Note(text="a")
        await note.save()
    async with _as(bob):
        again = await m.Note.find_or_fail(note.id)
        again.created_by_id = None  # pyright: ignore[reportAttributeAccessIssue]
        again.updated_by_id = None  # pyright: ignore[reportAttributeAccessIssue]
        await again.save()
    assert _stamps(await _row(m.Note, note.id)) == (None, None)


async def test_a_has_many_changed_in_memory_does_not_move_updated_by(m: Shapes) -> None:
    """Only the row's own columns count as a change: a has-many collection changed in memory writes nothing to the
    row, so saving it keeps `updated_by`."""
    from sqlalchemy.orm.attributes import set_committed_value

    ada, bob = await _user("ada@example.test"), await _user("bob@example.test")
    async with _as(ada):
        board = m.Board(text="b")
        await board.save()
        card = m.Card(text="c", board_id=board.id)
        await card.save()
        board_id, card_id = board.id, card.id
    async with _as(bob):
        board = await m.Board.find_or_fail(board_id)
        set_committed_value(board, "cards", await board.related("cards"))  # the collection, loaded
        board.cards.append(m.Card(text="in memory only"))
        await board.save()
    assert _stamps(await _row(m.Board, board_id)) == (ada, ada)
    assert (await _row(m.Card, card_id))["text"] == "c"
