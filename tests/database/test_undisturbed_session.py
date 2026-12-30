"""When the checks around a session's statements may be skipped (17tnw2bx7vp): only while nothing is wrong with it.

`undisturbed(session)` answers it once for `guarded`, `BastTransaction` and the listeners. Each way it must say no has a
test here that uses the session: a refusal noted, a session given up, a transaction that is not active, a savepoint.
What a refused statement then does is tests/database/test_refused_statement.py. It reads `Session._transaction` and
`SessionTransaction._state`, SQLAlchemy's own, so the last tests pin what those mean.
"""

from collections.abc import Callable, Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from sqlalchemy.orm.session import SessionTransactionState

from bast import Model, TransactionRolledBack, field
from bast._context import context, current_context, system
from bast.database import Database, rolled_back
from bast.database.rolled_back import GIVEN_UP, undisturbed
from bast.errors import InvalidInput
from bast.models import registry

SYSTEM = system("test")
SELECT = sa.text("SELECT 1")

USES: dict[str, Callable[[Session], Any]] = {
    "execute": lambda s: s.execute(SELECT),
    "scalar": lambda s: s.scalar(SELECT),
    "scalars": lambda s: s.scalars(SELECT),
    "connection": lambda s: s.connection(),
    "flush": lambda s: s.flush(),
    "commit": lambda s: s.commit(),
    "begin": lambda s: s.begin_nested(),
}
every_use = pytest.mark.parametrize("use", USES.values(), ids=USES)


@pytest.fixture(autouse=True)
def thing(fresh_process: None) -> Iterator[type[Any]]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class UsThing(Model):
            name: str = field(max_length=20, unique=True)

            class Meta:
                global_model = True

        yield UsThing


@pytest.fixture
async def stored(thing: type[Any], database: Database) -> type[Any]:
    async with context(actor=SYSTEM, org=None):
        await thing(name="taken").save()
    return thing


async def names(thing: type[Any]) -> set[str]:
    async with context(actor=SYSTEM, org=None):
        return {row.name for row in await thing.query().get()} - {"taken"}


async def in_session(work: Callable[[Session], Any]) -> Any:
    return await current_context().session.run_sync(work)


async def refused_on_the_connection(thing: Any) -> None:
    """Noted and not yet rolled back: a statement on the connection returns past `guarded`."""
    connection = await current_context().session.connection()
    with pytest.raises(DBAPIError):
        await connection.execute(sa.insert(thing.__table__).values(name="taken"))


# --- skipped -----------------------------------------------------------------------------------------


async def test_no_check_runs_while_nothing_is_wrong(stored: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    checks = {name: getattr(rolled_back, name) for name in ("refuse_given_up", "_roll_back_marked", "_has_failed")}

    def only_when_disturbed(check: Callable[[Session], Any]) -> Callable[[Session], Any]:
        def look(session: Session) -> Any:  # as a savepoint begins its transaction is not active yet: that is checked
            assert not undisturbed(session), "a session with nothing wrong was looked into"
            return check(session)

        return look

    for name, check in checks.items():
        monkeypatch.setattr(rolled_back, name, only_when_disturbed(check))
    async with context(actor=SYSTEM, org=None) as ctx:
        for name, use in USES.items():
            if name != "begin":
                await in_session(use)
        async with ctx.session.begin_nested():
            await stored(name="inside").save()
        await stored(name="after").save()
    monkeypatch.undo()
    assert await names(stored) == {"inside", "after"}


# --- never skipped -----------------------------------------------------------------------------------


@every_use
async def test_a_noted_refusal_is_seen_by_every_use(stored: Any, use: Callable[[Session], Any]) -> None:
    with pytest.raises(TransactionRolledBack):
        async with context(actor=SYSTEM, org=None):
            await stored(name="early").save()
            await refused_on_the_connection(stored)
            assert not await in_session(undisturbed)
            with pytest.raises(TransactionRolledBack):
                await in_session(use)
    assert await names(stored) == set()


@every_use
async def test_a_session_given_up_is_refused_to_every_use(stored: Any, use: Callable[[Session], Any]) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        ctx.session.info[GIVEN_UP] = True
        try:
            assert not await in_session(undisturbed)
            with pytest.raises(TransactionRolledBack, match="did not say whether the commit"):
                await in_session(use)
        finally:
            del ctx.session.info[GIVEN_UP]


@every_use
async def test_a_transaction_rolled_back_already_is_refused_to_every_use(stored: Any, use: Callable[[Session], Any]) -> None:
    with pytest.raises(TransactionRolledBack):
        async with context(actor=SYSTEM, org=None):
            with pytest.raises(InvalidInput):
                await stored(name="taken").save()
            assert not await in_session(undisturbed)
            with pytest.raises(TransactionRolledBack):
                await in_session(use)


@pytest.mark.parametrize("state", list(SessionTransactionState), ids=lambda state: state.name)
async def test_only_an_active_transaction_is_undisturbed(stored: Any, state: SessionTransactionState) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        await in_session(USES["execute"])
        transaction: Any = ctx.session.sync_session.get_transaction()
        before = transaction._state
        transaction._state = state
        try:
            assert undisturbed(ctx.session.sync_session) is (state is SessionTransactionState.ACTIVE)
        finally:
            transaction._state = before


async def test_a_refusal_in_a_savepoint_is_seen_inside_it_and_forgotten_after_it(stored: Any) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        await stored(name="early").save()
        with pytest.raises(TransactionRolledBack):
            async with ctx.session.begin_nested():
                await refused_on_the_connection(stored)
                assert not await in_session(undisturbed)
                with pytest.raises(TransactionRolledBack):
                    await in_session(USES["execute"])
                assert not await in_session(undisturbed)  # rolled back: the savepoint waits for its block to end
        assert await in_session(undisturbed)
        await stored(name="late").save()
    assert await names(stored) == {"early", "late"}


async def test_a_refusal_around_a_savepoint_is_seen_inside_it(stored: Any) -> None:
    """The savepoint is active itself: only what was noted tells."""

    def note_the_outer(session: Session) -> None:
        session.info["bast_refused_transaction"] = session.get_transaction()

    with pytest.raises(TransactionRolledBack):
        async with context(actor=SYSTEM, org=None) as ctx:
            await stored(name="early").save()
            connection = await ctx.session.connection()
            async with ctx.session.begin_nested():
                await in_session(note_the_outer)
                assert not await in_session(undisturbed)
                with pytest.raises(TransactionRolledBack):
                    await connection.execute(SELECT)
    assert await names(stored) == set()


async def test_a_statement_on_the_connection_itself_is_refused_after_each(stored: Any) -> None:
    with pytest.raises(TransactionRolledBack):
        async with context(actor=SYSTEM, org=None) as ctx:
            connection = await ctx.session.connection()
            await refused_on_the_connection(stored)
            with pytest.raises(TransactionRolledBack):  # noted
                await connection.execute(SELECT)
            with pytest.raises(TransactionRolledBack):
                await in_session(USES["execute"])
            with pytest.raises(TransactionRolledBack):  # rolled back
                await connection.execute(SELECT)


async def test_a_transaction_committed_by_its_own_method_is_refused(stored: Any) -> None:
    """`BastTransaction.commit` reaches the database past `guarded`."""
    with pytest.raises(TransactionRolledBack):
        async with context(actor=SYSTEM, org=None) as ctx:
            await stored(name="early").save()
            await refused_on_the_connection(stored)
            transaction = ctx.session.sync_session.get_transaction()
            assert transaction is not None
            with pytest.raises(TransactionRolledBack):
                await in_session(lambda _: transaction.commit())
            assert not ctx.session.is_active  # rolled back at once, not only refused
    assert await names(stored) == set()


async def test_a_refusal_swallowed_during_a_flush_is_raised_by_that_flush(stored: Any) -> None:
    """Nothing was wrong as the flush began: it is looked for again as it ends."""

    def swallow(mapper: Any, connection: sa.Connection, target: Any) -> None:
        with pytest.raises(DBAPIError):
            connection.execute(sa.insert(stored.__table__).values(name="taken"))

    event.listen(stored, "after_insert", swallow)
    try:
        with pytest.raises(TransactionRolledBack):
            async with context(actor=SYSTEM, org=None) as ctx:
                ctx.session.add(stored(name="early"))
                assert await in_session(undisturbed)
                with pytest.raises(TransactionRolledBack):
                    await in_session(USES["flush"])
                assert not ctx.session.is_active
    finally:
        event.remove(stored, "after_insert", swallow)
    assert await names(stored) == set()


async def test_a_savepoint_block_that_ends_after_a_caught_refusal_is_undone(stored: Any) -> None:
    def block(session: Session) -> None:
        with pytest.raises(TransactionRolledBack), session.begin_nested():
            with pytest.raises(DBAPIError):
                session.connection().execute(sa.insert(stored.__table__).values(name="taken"))
        assert session.get_nested_transaction() is None
        assert undisturbed(session)

    async with context(actor=SYSTEM, org=None):
        await stored(name="early").save()
        await in_session(block)
    assert await names(stored) == {"early"}


# --- what SQLAlchemy's private state means -----------------------------------------------------------


def test_a_session_transaction_has_the_states_bast_knows() -> None:
    """A new one may need its own answer in `undisturbed`: read SQLAlchemy's change before adding it here."""
    assert [state.name for state in SessionTransactionState] == [
        "ACTIVE", "PREPARED", "COMMITTED", "DEACTIVE", "CLOSED", "PROVISIONING_CONNECTION",
    ]  # fmt: skip


async def test_the_private_state_agrees_with_the_public_answers(stored: Any) -> None:
    def told(session: Any) -> tuple[bool, bool]:
        """Whether the session is in a transaction and it is usable, by SQLAlchemy's public API, checked against what
        `undisturbed` reads."""
        innermost = session.get_nested_transaction() or session.get_transaction()
        assert session._transaction is innermost
        assert (innermost is None) is (not session.in_transaction())
        if innermost is not None:
            assert (innermost._state is SessionTransactionState.ACTIVE) is session.is_active is innermost.is_active
            assert (innermost._state is SessionTransactionState.DEACTIVE) is (not session.is_active)
        return session.in_transaction(), session.is_active

    def walk(session: Session) -> None:
        assert told(session) == (False, True)
        session.execute(SELECT)
        assert told(session) == (True, True)
        savepoint = session.begin_nested()
        assert told(session) == (True, True)
        session.add(stored(name="taken"))
        with pytest.raises(Exception, match="(?i)unique|duplicate"):
            Session.flush(session)
        assert told(session) == (True, False)
        savepoint.rollback()
        assert told(session) == (True, True)
        with session.begin_nested():
            assert told(session) == (True, True)
        assert told(session) == (True, True)
        session.rollback()
        assert told(session) == (False, True)

    async with context(actor=SYSTEM, org=None):
        await in_session(walk)
