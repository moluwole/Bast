"""What code still does inside a savepoint that a refusal has finished is discarded as the block ends, however it ends:
the surrounding context, which goes on and commits, stores none of it (17tnw2bx91h). That is so for a `save()` or
`delete()` that raised `TransactionRolledBack`, and for a change made without either."""

import inspect
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import SessionTransaction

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


# --- SQLAlchemy internals ------------------------------------------------------------------------


async def test_sqlalchemy_internal_pin_restore_snapshot_discards_what_is_pending(stored: Any) -> None:
    """`BastTransaction` calls `SessionTransaction._restore_snapshot(dirty_only=...)`, which is private. If this fails
    after an upgrade of SQLAlchemy, see what `SessionTransaction.rollback()` calls now to discard the state of a
    session "changed on a non-active transaction", and call that in `bast.database.rolled_back`."""
    restore: Any = getattr(SessionTransaction, "_restore_snapshot", None)
    assert restore is not None, "SQLAlchemy no longer has SessionTransaction._restore_snapshot"
    assert list(inspect.signature(restore).parameters) == ["self", "dirty_only"]
    _, thing = stored
    async with context(actor=SYSTEM, org=None):
        rows = {row.name: row for row in await thing.query().get()}
        session = current_context().session
        savepoint = await session.begin_nested()
        with pytest.raises(InvalidInput):
            await thing(name="taken").save()
        added = thing(name="never")
        session.add(added)
        rows["kept"].name = "never"
        await session.delete(rows["taken"])
        restore(savepoint.sync_transaction, dirty_only=True)
        assert (list(session.new), list(session.dirty), list(session.deleted)) == ([], [], [])
        assert added not in session
        assert sa.inspect(rows["kept"]).expired
        await savepoint.rollback()
