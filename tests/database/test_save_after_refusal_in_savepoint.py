"""What code still does inside a savepoint that a refusal has finished is discarded as the block ends, however it ends:
the surrounding context, which goes on and commits, stores none of it (17tnw2bx91h). That is so for a `save()` or
`delete()` that raised `TransactionRolledBack`, and for a change made without either. After a savepoint ended by hand
inside its block, only a block in which a call raised is discarded."""

import contextlib
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, InvalidRequestError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from bast import Model, TransactionRolledBack, field
from bast._context import context, current_context, system
from bast.database import Database
from bast.errors import InvalidInput
from bast.models import registry

SYSTEM = system("test")

type Use = Callable[[], Awaitable[None]]


@pytest.fixture(autouse=True)
def models(fresh_process: None) -> Iterator[tuple[type[Any], type[Any]]]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class SrOwner(Model):
            name: str = field(max_length=20, unique=True)

            class Meta:
                global_model = True

        class SrThing(Model):
            name: str = field(max_length=20, unique=True)
            owner: SrOwner | None

            class Meta:
                global_model = True

        yield SrOwner, SrThing


@pytest.fixture
async def stored(models: tuple[type[Any], type[Any]], database: Database) -> tuple[type[Any], type[Any]]:
    async with context(actor=SYSTEM, org=None):
        await models[1](name="kept").save()
        await models[1](name="taken").save()
    return models


async def names(model: Any) -> set[str]:
    async with context(actor=SYSTEM, org=None):
        return {row.name for row in await model.query().get()}


async def kept_owner_id(thing: Any) -> Any:
    async with context(actor=SYSTEM, org=None):
        return (await thing.where(name="kept").first()).owner_id


async def left_normally(thing: Any, use: Use) -> None:
    with pytest.raises(TransactionRolledBack):
        async with current_context().session.begin_nested():
            with pytest.raises(InvalidInput):
                await thing(name="taken").save()
            await use()


async def left_by_an_error(thing: Any, use: Use) -> None:
    with pytest.raises(LookupError):
        async with current_context().session.begin_nested():
            with pytest.raises(InvalidInput):
                await thing(name="taken").save()
            await use()
            raise LookupError


async def rolled_back_by_hand(thing: Any, use: Use) -> None:
    savepoint = await current_context().session.begin_nested()
    with pytest.raises(InvalidInput):
        await thing(name="taken").save()
    await use()
    await savepoint.rollback()


every_end = pytest.mark.parametrize(
    "finished_savepoint", [left_normally, left_by_an_error, rolled_back_by_hand], ids=lambda f: f.__name__
)


@every_end
async def test_a_new_record_is_not_stored(stored: Any, finished_savepoint: Any) -> None:
    _, thing = stored

    async def use() -> None:
        with pytest.raises(TransactionRolledBack):
            await thing(name="never").save()

    async with context(actor=SYSTEM, org=None):
        await finished_savepoint(thing, use)
        await thing(name="late").save()
    assert await names(thing) == {"kept", "taken", "late"}


@every_end
async def test_a_change_of_a_loaded_record_is_not_stored(stored: Any, finished_savepoint: Any) -> None:
    _, thing = stored
    async with context(actor=SYSTEM, org=None):
        kept = await thing.where(name="kept").first()

        async def use() -> None:
            kept.name = "never"
            with pytest.raises(TransactionRolledBack):
                await kept.save()

        await finished_savepoint(thing, use)
        await thing(name="late").save()
    assert await names(thing) == {"kept", "taken", "late"}


@every_end
async def test_an_unsaved_parent_of_a_new_record_is_not_stored(stored: Any, finished_savepoint: Any) -> None:
    owner, thing = stored

    async def use() -> None:
        with pytest.raises(TransactionRolledBack):
            await thing(name="never", owner=owner(name="never")).save()

    async with context(actor=SYSTEM, org=None):
        await finished_savepoint(thing, use)
        await thing(name="late").save()
    assert await names(owner) == set()
    assert await names(thing) == {"kept", "taken", "late"}


@every_end
async def test_an_unsaved_parent_of_a_loaded_record_is_not_stored(stored: Any, finished_savepoint: Any) -> None:
    owner, thing = stored
    async with context(actor=SYSTEM, org=None):
        kept = await thing.where(name="kept").first()

        async def use() -> None:
            kept.owner = owner(name="never")
            with pytest.raises(TransactionRolledBack):
                await kept.save()

        await finished_savepoint(thing, use)
        await thing(name="late").save()
    assert await names(owner) == set()
    assert await kept_owner_id(thing) is None


@every_end
@pytest.mark.parametrize("loaded_in", ["this context", "an earlier context"])
async def test_a_record_whose_delete_raised_is_still_stored(
    stored: Any, finished_savepoint: Any, loaded_in: str
) -> None:
    _, thing = stored
    async with context(actor=SYSTEM, org=None):
        kept = await thing.where(name="kept").first()
    async with context(actor=SYSTEM, org=None):
        if loaded_in == "this context":
            kept = await thing.where(name="kept").first()

        async def use() -> None:
            with pytest.raises(TransactionRolledBack):
                await kept.delete()

        await finished_savepoint(thing, use)
        await thing(name="late").save()
    assert await names(thing) == {"kept", "taken", "late"}


# --- changes made without save() -----------------------------------------------------------------


@every_end
@pytest.mark.parametrize("then_saves_another", [False, True])
async def test_a_field_set_without_save_is_not_stored(
    stored: Any, finished_savepoint: Any, then_saves_another: bool
) -> None:
    _, thing = stored
    async with context(actor=SYSTEM, org=None):
        kept = await thing.where(name="kept").first()

        async def use() -> None:
            kept.name = "never"
            if then_saves_another:
                with pytest.raises(TransactionRolledBack):
                    await thing(name="never either").save()

        await finished_savepoint(thing, use)
        await thing(name="late").save()
    assert await names(thing) == {"kept", "taken", "late"}


@every_end
async def test_a_record_added_to_the_session_is_not_stored(stored: Any, finished_savepoint: Any) -> None:
    _, thing = stored

    async def use() -> None:
        current_context().session.add(thing(name="never"))

    async with context(actor=SYSTEM, org=None):
        await finished_savepoint(thing, use)
        await thing(name="late").save()
    assert await names(thing) == {"kept", "taken", "late"}


# --- what stays ----------------------------------------------------------------------------------


@every_end
async def test_work_done_before_the_savepoint_is_stored(stored: Any, finished_savepoint: Any) -> None:
    """Saved before it, or only set or added: opening the savepoint writes those first."""
    _, thing = stored
    async with context(actor=SYSTEM, org=None):
        kept = await thing.where(name="kept").first()
        await thing(name="saved before").save()
        current_context().session.add(thing(name="added before"))
        kept.name = "set before"

        async def use() -> None:
            kept.name = "never"
            with pytest.raises(TransactionRolledBack):
                await kept.save()

        await finished_savepoint(thing, use)
    assert await names(thing) == {"set before", "taken", "saved before", "added before"}


@every_end
async def test_a_changed_record_read_again_after_the_block_can_be_changed_and_saved(
    stored: Any, finished_savepoint: Any
) -> None:
    _, thing = stored
    async with context(actor=SYSTEM, org=None):
        kept = await thing.where(name="kept").first()

        async def use() -> None:
            kept.name = "never"
            with pytest.raises(TransactionRolledBack):
                await kept.save()
            assert kept.name == "never"  # readable until the block ends, to log it say

        await finished_savepoint(thing, use)
        again = await thing.where(name="kept").first()
        assert again is kept
        assert kept.name == "kept"
        kept.name = "changed"
        await kept.save()
    assert await names(thing) == {"changed", "taken"}


# --- a savepoint inside a savepoint --------------------------------------------------------------


@every_end
async def test_a_finished_inner_savepoint_leaves_the_outer_ones_work(stored: Any, finished_savepoint: Any) -> None:
    _, thing = stored
    async with context(actor=SYSTEM, org=None):
        kept = await thing.where(name="kept").first()

        async def use() -> None:
            kept.name = "never"
            with pytest.raises(TransactionRolledBack):
                await kept.save()
            with pytest.raises(TransactionRolledBack):
                await thing(name="never either").save()

        async with current_context().session.begin_nested():
            await thing(name="outer before").save()
            await finished_savepoint(thing, use)
            await thing(name="outer after").save()
    assert await names(thing) == {"kept", "taken", "outer before", "outer after"}


@every_end
async def test_a_finished_outer_savepoint_discards_what_an_inner_one_stored(
    stored: Any, finished_savepoint: Any
) -> None:
    """The refusal comes after the inner block ended well: its work goes with the outer one, and so does what follows."""
    _, thing = stored

    async def refused_after_an_inner_savepoint(use: Use) -> None:
        async with current_context().session.begin_nested():
            await thing(name="inner").save()
        with pytest.raises(InvalidInput):
            await thing(name="taken").save()
        await use()

    async def use() -> None:
        with pytest.raises(TransactionRolledBack):
            await thing(name="never").save()

    async with context(actor=SYSTEM, org=None):
        session = current_context().session
        if finished_savepoint is rolled_back_by_hand:
            savepoint = await session.begin_nested()
            await refused_after_an_inner_savepoint(use)
            await savepoint.rollback()
        else:
            error = LookupError if finished_savepoint is left_by_an_error else TransactionRolledBack
            with pytest.raises(error):
                async with session.begin_nested():
                    await refused_after_an_inner_savepoint(use)
                    if error is LookupError:
                        raise LookupError
        await thing(name="late").save()
    assert await names(thing) == {"kept", "taken", "late"}


# --- a transaction of the app's own session -------------------------------------------------------


@pytest.mark.parametrize("error", [TransactionRolledBack, LookupError])
async def test_a_finished_transaction_leaves_nothing_for_the_sessions_next_one(
    stored: Any, database: Database, error: type[Exception]
) -> None:
    _, thing = stored
    async with database.session() as session:
        with pytest.raises(error):
            async with session.begin():
                with pytest.raises(DBAPIError):
                    await session.execute(sa.insert(thing.__table__).values(name="taken"))
                session.add(thing(name="never"))
                if error is LookupError:
                    raise LookupError
        async with session.begin():
            session.add(thing(name="late"))
    assert await names(thing) == {"kept", "taken", "late"}


# --- a savepoint ended by hand inside its block --------------------------------------------------


async def saved(thing: Any, kept: Any) -> None:
    await thing(name="never").save()


async def changed(thing: Any, kept: Any) -> None:
    kept.name = "never"
    await kept.save()


async def deleted(thing: Any, kept: Any) -> None:
    await kept.delete()


async def refused_then_rolled_back(thing: Any, savepoint: Any) -> None:
    with pytest.raises(InvalidInput):
        await thing(name="taken").save()
    await savepoint.rollback()


async def rolled_back(thing: Any, savepoint: Any) -> None:
    await savepoint.rollback()


async def committed(thing: Any, savepoint: Any) -> None:
    await savepoint.commit()


every_hand_end = pytest.mark.parametrize(
    "end", [refused_then_rolled_back, rolled_back, committed], ids=lambda f: f.__name__
)


@every_hand_end
@pytest.mark.parametrize("left_by", ["its end", "an error"])
@pytest.mark.parametrize("write", [saved, changed, deleted], ids=lambda f: f.__name__)
async def test_a_write_that_raised_after_the_savepoint_was_ended_by_hand_is_not_stored(
    stored: Any, end: Any, left_by: str, write: Any
) -> None:
    """SQLAlchemy refuses every use of the session for the rest of the block."""
    _, thing = stored
    async with context(actor=SYSTEM, org=None):
        kept = await thing.where(name="kept").first()
        with contextlib.suppress(LookupError):
            async with current_context().session.begin_nested() as savepoint:
                await end(thing, savepoint)
                with pytest.raises(InvalidRequestError):
                    await write(thing, kept)
                if left_by == "an error":
                    raise LookupError
        await thing(name="late").save()
    assert await names(thing) == {"kept", "taken", "late"}


@every_hand_end
async def test_what_raised_nothing_after_the_savepoint_was_ended_by_hand_is_stored(stored: Any, end: Any) -> None:
    """No call told the app that the block was over, so nothing is dropped behind its back."""
    _, thing = stored
    async with context(actor=SYSTEM, org=None):
        kept = await thing.where(name="kept").first()
        async with current_context().session.begin_nested() as savepoint:
            await end(thing, savepoint)
            current_context().session.add(thing(name="added"))
            kept.name = "set"
    assert await names(thing) == {"set", "taken", "added"}


@every_hand_end
async def test_a_savepoint_after_one_ended_by_hand_stores_its_work(stored: Any, end: Any) -> None:
    """Healthy ones, and one ended by hand in which nothing raised: what the first was told ends with it."""
    _, thing = stored
    async with context(actor=SYSTEM, org=None):
        session = current_context().session
        async with session.begin_nested() as savepoint:
            await end(thing, savepoint)
            with pytest.raises(InvalidRequestError):
                await thing(name="never").save()
        async with session.begin_nested():
            await thing(name="saved").save()
            session.add(thing(name="added"))
        async with session.begin_nested() as savepoint:
            await savepoint.commit()
            session.add(thing(name="added after"))
    assert await names(thing) == {"kept", "taken", "saved", "added", "added after"}


@every_hand_end
async def test_an_inner_savepoint_ended_by_hand_leaves_the_outer_ones_work(stored: Any, end: Any) -> None:
    _, thing = stored
    async with context(actor=SYSTEM, org=None):
        session = current_context().session
        async with session.begin_nested() as outer:
            await thing(name="outer before").save()
            async with session.begin_nested() as inner:
                await end(thing, inner)
                with pytest.raises(InvalidRequestError):
                    await thing(name="never").save()
            await thing(name="outer after").save()
            await outer.commit()
            session.add(thing(name="added"))
    assert await names(thing) == {"kept", "taken", "outer before", "outer after", "added"}


async def test_an_outer_savepoint_ended_inside_an_inner_block_discards_what_raised_in_either(stored: Any) -> None:
    _, thing = stored
    async with context(actor=SYSTEM, org=None):
        session = current_context().session
        async with session.begin_nested() as outer:
            async with session.begin_nested():
                await outer.rollback()
                with pytest.raises(InvalidRequestError):
                    await thing(name="never").save()
            with pytest.raises(InvalidRequestError):
                await thing(name="never either").save()
        await thing(name="late").save()
    assert await names(thing) == {"kept", "taken", "late"}


# --- records of another session ------------------------------------------------------------------


@pytest.mark.parametrize("error", [TransactionRolledBack, LookupError])
async def test_a_record_moved_to_another_session_is_left_alone(
    stored: Any, database: Database, error: type[Exception]
) -> None:
    """One saved, and one deleted, in the savepoint before the refusal: neither is this session's as the block ends."""
    _, thing = stored
    async with database.session() as other, context(actor=SYSTEM, org=None):
        session = current_context().session
        kept, moved = await thing.where(name="kept").first(), thing(name="moved")
        with pytest.raises(error):
            async with session.begin_nested():
                await moved.save()
                await kept.delete()
                with pytest.raises(InvalidInput):
                    await thing(name="taken").save()
                session.expunge(kept)
                other.add_all([kept, moved])
                session.add(thing(name="never"))
                if error is LookupError:
                    raise LookupError
        assert kept in other
        assert moved in other
        await thing(name="late").save()
        other.expunge_all()
    assert await names(thing) == {"kept", "taken", "late"}


async def test_a_deleted_record_that_holds_another_copy_of_a_parent_is_kept(stored: Any) -> None:
    """Loaded in an earlier context with its parent, which this context has loaded too."""
    owner, thing = stored
    async with context(actor=SYSTEM, org=None):
        row = thing(name="row", owner=owner(name="parent"))
        await row.save()
    async with context(actor=SYSTEM, org=None):
        parent = await owner.where(name="parent").first()
        session = current_context().session
        with pytest.raises(TransactionRolledBack):
            async with session.begin_nested():
                with pytest.raises(InvalidInput):
                    await thing(name="taken").save()
                await session.delete(row)
        assert parent in session
        await thing(name="late").save()
    assert await names(thing) == {"kept", "taken", "row", "late"}


# --- an app's own mapped classes -----------------------------------------------------------------


async def test_a_new_record_whose_relation_takes_its_children_along_is_discarded(database: Database) -> None:
    """Bast's models never do: expunging such a parent expunges its children too."""

    class Base(DeclarativeBase):
        pass

    class Parent(Base):
        __tablename__ = "sr_parent"
        id: Mapped[int] = mapped_column(primary_key=True)
        children: Mapped[list["Child"]] = relationship(cascade="all, delete-orphan")

    class Child(Base):
        __tablename__ = "sr_child"
        id: Mapped[int] = mapped_column(primary_key=True)
        parent_id: Mapped[int] = mapped_column(sa.ForeignKey("sr_parent.id"))

    async with database.session() as session:
        with pytest.raises(TransactionRolledBack):
            async with session.begin():
                with pytest.raises(DBAPIError):
                    await session.execute(sa.text("SELECT * FROM sr_no_such_table"))
                session.add(Parent(children=[Child(), Child()]))
        assert list(session.new) == []


# --- SQLAlchemy ----------------------------------------------------------------------------------


@pytest.mark.parametrize("finished_savepoint", [left_normally, left_by_an_error], ids=lambda f: f.__name__)
async def test_discarding_warns_of_nothing(
    stored: Any, finished_savepoint: Any, recwarn: pytest.WarningsRecorder
) -> None:
    _, thing = stored

    async def use() -> None:
        with pytest.raises(TransactionRolledBack):
            await thing(name="never").save()

    async with context(actor=SYSTEM, org=None):
        recwarn.clear()
        await finished_savepoint(thing, use)
        assert [str(warning.message) for warning in recwarn] == []


async def test_sqlalchemy_internal_pin_the_session_names_the_block_it_is_in(database: Database) -> None:
    """`guarded` reads `Session._trans_context_manager`, which is private, to know that a call was refused because the
    savepoint of the current block has ended. If this fails after an upgrade of SQLAlchemy, see what
    `TransactionalContext._trans_ctx_check` reads now, and read that in `bast.database.rolled_back`."""
    async with database.session() as session:
        inside: Any = session.sync_session
        assert inside._trans_context_manager is None
        async with session.begin(), session.begin_nested() as savepoint:
            assert inside._trans_context_manager is savepoint.sync_transaction
            await savepoint.commit()
            assert inside._trans_context_manager is savepoint.sync_transaction
            with pytest.raises(InvalidRequestError, match="closed transaction inside context manager"):
                await session.execute(sa.select(1))
        assert inside._trans_context_manager is None
