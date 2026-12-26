"""A statement the database refuses finishes its context, on every database (17tnw2bwk0q).

Whatever sent the statement (a save, `update()`, a query, the session itself) and whichever database refused it:
the context's earlier work is undone, every later use raises `TransactionRolledBack`, and nothing is stored, even
when the app catches the refusal and the context ends normally. A savepoint is the way to try something and go on.
The refusals are the real drivers'.
"""

import asyncio
import contextvars
import logging
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import bast
from bast import Action, Bast, Context, Model, Settings, TransactionRolledBack, field
from bast._context import child_context, context, current_context, open_context, system
from bast.actions import registry as actions
from bast.audit import AuditEntry
from bast.database import Database
from bast.errors import BastError, ConfigurationError, InvalidInput
from bast.models import registry
from bast.pipeline import run_action
from bast.testing.database import create_tables, drop_tables, test_database_url

SYSTEM = system("test")
SECRET = "secret-value"

type Refused = Callable[[Any], Awaitable[Any]]


def declare() -> type[Any]:
    class RsThing(Model):
        name: str = field(max_length=20, unique=True)
        n: int = 0

        class Meta:
            global_model = True

    return RsThing


@pytest.fixture(autouse=True)
def thing(fresh_process: None) -> Iterator[type[Any]]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        yield declare()


@pytest.fixture
async def stored(thing: type[Any], database: Database) -> type[Any]:
    """The model, with the rows "a", "d1", "d2" and one named `SECRET`, which every refusal here collides with."""
    await seed(thing)
    return thing


async def seed(thing: type[Any]) -> None:
    async with context(actor=SYSTEM, org=None):
        for name in ("a", "d1", "d2", SECRET):
            await thing(name=name).save()


async def names(thing: type[Any]) -> set[str]:
    """The names stored now, apart from the seeded ones."""
    async with context(actor=SYSTEM, org=None):
        return {row.name for row in await thing.query().get()} - {"a", "d1", "d2", SECRET}


def session() -> Any:
    return current_context().session


async def saved_twice(thing: Any) -> None:
    await thing(name=SECRET).save()


async def updated(thing: Any) -> None:
    await thing.where(name="a").update(name=SECRET)


async def autoflushed(thing: Any) -> None:
    session().add(thing(name=SECRET))
    await thing.query().count()


async def executed(thing: Any) -> None:
    await session().execute(sa.insert(thing.__table__).values(name=SECRET, n=1))


async def sent_on_the_connection(thing: Any) -> None:
    connection = await session().connection()
    await connection.execute(sa.insert(thing.__table__).values(name=SECRET, n=1))


async def wrong_sql(thing: Any) -> None:
    await session().execute(sa.text("SELECT * FROM rs_no_such_table"))


async def updated_in_a_child(thing: Any) -> None:
    async with child_context(current_context(), actor=system("child"), organization_id=0):
        await updated(thing)


REFUSED: tuple[Refused, ...] = (
    saved_twice, updated, autoflushed, executed, sent_on_the_connection, wrong_sql, updated_in_a_child,
)
every_refusal = pytest.mark.parametrize("refused", REFUSED, ids=lambda f: f.__name__)


@every_refusal
async def test_the_next_query_and_the_next_save_say_the_context_was_rolled_back(stored: Any, refused: Refused) -> None:
    with pytest.raises(TransactionRolledBack):
        async with context(actor=SYSTEM, org=None):
            await stored(name="early").save()
            with pytest.raises((BastError, DBAPIError)) as first:
                await refused(stored)
            assert not isinstance(first.value, TransactionRolledBack)  # the refusal itself is answered as before
            with pytest.raises(TransactionRolledBack):
                await stored.query().count()
            with pytest.raises(TransactionRolledBack):
                await stored(name="late").save()
    assert await names(stored) == set()


@every_refusal
async def test_a_context_that_catches_a_refusal_and_ends_normally_fails_and_stores_nothing(
    stored: Any, refused: Refused
) -> None:
    """PostgreSQL turned this commit into a rollback and said nothing: the context seemed to have succeeded."""
    with pytest.raises(TransactionRolledBack):
        async with context(actor=SYSTEM, org=None):
            await stored(name="early").save()
            with pytest.raises((BastError, DBAPIError)):
                await refused(stored)
    assert await names(stored) == set()


async def test_a_second_statement_on_the_connection_itself_is_refused(stored: Any) -> None:
    with pytest.raises(TransactionRolledBack):
        async with context(actor=SYSTEM, org=None):
            connection = await session().connection()
            with pytest.raises(DBAPIError):
                await connection.execute(sa.insert(stored.__table__).values(name=SECRET, n=1))
            with pytest.raises(TransactionRolledBack):
                await connection.execute(sa.insert(stored.__table__).values(name="late", n=1))
    assert await names(stored) == set()


async def test_a_connection_held_since_before_the_rollback_is_refused_too(stored: Any) -> None:
    """It would begin a transaction of its own, which nothing ends."""
    with pytest.raises(TransactionRolledBack):
        async with context(actor=SYSTEM, org=None):
            connection = await session().connection()
            with pytest.raises(InvalidInput):
                await updated(stored)
            with pytest.raises(TransactionRolledBack):
                await connection.execute(sa.insert(stored.__table__).values(name="late", n=1))
            assert not connection.in_transaction()
    assert await names(stored) == set()


async def test_a_refusal_swallowed_during_a_flush_finishes_the_context(stored: Any) -> None:
    def swallow(mapper: Any, connection: sa.Connection, target: Any) -> None:
        with pytest.raises(DBAPIError):
            connection.execute(sa.insert(stored.__table__).values(name=SECRET, n=1))

    sa.event.listen(stored, "after_insert", swallow)
    try:
        with pytest.raises(TransactionRolledBack):
            async with context(actor=SYSTEM, org=None):
                await stored(name="early").save()
    finally:
        sa.event.remove(stored, "after_insert", swallow)
    assert await names(stored) == set()


async def test_a_session_joined_to_a_savepoint_of_the_caller_is_finished_too(stored: Any, database: Database) -> None:
    async with database.engine.connect() as connection, connection.begin():
        await connection.execute(sa.insert(stored.__table__).values(name="outer", n=1))
        async with connection.begin_nested(), database.session(bind=connection) as joined:
            with pytest.raises(DBAPIError):
                await joined.execute(sa.insert(stored.__table__).values(name=SECRET, n=1))
            with pytest.raises(TransactionRolledBack):
                await joined.execute(sa.select(1))
            await joined.rollback()


async def test_a_refusal_inside_a_plain_delete_keeps_its_own_error(stored: Any) -> None:
    """`delete_actions` fails the transaction itself, which the refusal has already done."""
    from bast.models.on_delete import delete_actions

    with pytest.raises(DBAPIError):
        async with context(actor=SYSTEM, org=None):
            async with delete_actions(session(), stored, [1]):
                await executed(stored)


async def test_another_tasks_refusal_beside_a_usage_check_finishes_the_context(stored: Any) -> None:
    from bast.ai.usage_store import _check_savepoint  # pyright: ignore[reportPrivateUsage]

    async def refused_beside() -> None:
        with pytest.raises(InvalidInput):
            await updated(stored)

    with pytest.raises(TransactionRolledBack):
        async with context(actor=SYSTEM, org=None) as ctx:
            await stored(name="early").save()
            async with _check_savepoint(ctx):
                await asyncio.create_task(refused_beside())
    assert await names(stored) == set()


async def test_a_lock_not_granted_at_once_finishes_the_context(stored: Any, database: Database) -> None:
    async with database.engine.connect() as holder:
        locked = stored.__table__
        await holder.execute(sa.update(locked).where(locked.c.id == 1).values(n=9))
        try:
            with pytest.raises(TransactionRolledBack):
                async with context(actor=SYSTEM, org=None):
                    if database.engine.dialect.name != "sqlite":  # one writer at a time: nothing to save meanwhile
                        await stored(name="early").save()
                    with pytest.raises(DBAPIError):
                        await stored.where(id=1).for_update(nowait=True).get()
                    await holder.rollback()  # else SQLite could not store the failed context's audit entry
                    with pytest.raises(TransactionRolledBack):
                        await stored.query().count()
        finally:
            await holder.rollback()
    assert await names(stored) == set()


async def test_a_statement_cancelled_inside_the_context_finishes_it(stored: Any, database: Database) -> None:
    if database.engine.dialect.name in ("sqlite", "mssql"):
        pytest.skip("SQLite: tests/database/test_sqlite_cancel.py; SQL Server's driver can crash on a cancel (17tnw2bwgre)")
    async with database.engine.connect() as holder:
        locked = stored.__table__
        await holder.execute(sa.update(locked).where(locked.c.id == 1).values(n=9))
        with pytest.raises(TransactionRolledBack) as raised:
            async with context(actor=SYSTEM, org=None):
                await stored(name="early").save()
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(0.5):
                        await stored.where(id=1).update(n=1)
                with pytest.raises(TransactionRolledBack):
                    await stored.query().count()
        await holder.rollback()
    assert raised.value.database is None  # nothing was refused
    assert await names(stored) == set()


async def test_the_context_can_be_used_again_after_a_new_one_is_opened(stored: Any) -> None:
    with pytest.raises(InvalidInput):
        async with context(actor=SYSTEM, org=None):
            await updated(stored)
    async with context(actor=SYSTEM, org=None):
        await stored(name="next").save()
    assert await names(stored) == {"next"}


# --- savepoints ----------------------------------------------------------------------------------


@every_refusal
async def test_a_refusal_in_a_savepoint_undoes_only_the_savepoint(stored: Any, refused: Refused) -> None:
    async with context(actor=SYSTEM, org=None):
        await stored(name="early").save()
        with pytest.raises((BastError, DBAPIError)):
            async with session().begin_nested():
                await stored(name="inside").save()
                await refused(stored)
        await stored(name="late").save()
    assert await names(stored) == {"early", "late"}


@every_refusal
async def test_a_refusal_caught_inside_the_savepoint_fails_the_block_as_it_ends(stored: Any, refused: Refused) -> None:
    """The block's work is undone, so a normal end would hide the loss: it raises, and the context goes on."""
    async with context(actor=SYSTEM, org=None):
        await stored(name="early").save()
        with pytest.raises(TransactionRolledBack) as raised:
            async with session().begin_nested():
                await stored(name="inside").save()
                with pytest.raises((BastError, DBAPIError)):
                    await refused(stored)
                with pytest.raises(TransactionRolledBack):
                    await stored.query().count()
        assert raised.value.database is not None
        await stored(name="late").save()
    assert await names(stored) == {"early", "late"}


async def test_an_error_of_the_app_leaves_a_savepoint_that_a_refusal_finished(stored: Any) -> None:
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(LookupError):
            async with session().begin_nested():
                with pytest.raises(InvalidInput):
                    await updated(stored)
                raise LookupError
        await stored(name="late").save()
    assert await names(stored) == {"late"}


@pytest.mark.parametrize("refused", [saved_twice, updated], ids=lambda f: f.__name__)
async def test_a_savepoint_committed_by_hand_after_a_refusal_says_so_without_the_value(
    stored: Any, refused: Refused
) -> None:
    async with context(actor=SYSTEM, org=None):
        savepoint = await session().begin_nested()
        with pytest.raises(InvalidInput):
            await refused(stored)
        with pytest.raises(TransactionRolledBack) as raised:
            await savepoint.commit()
        assert SECRET not in "".join(traceback.format_exception(raised.value))
        await savepoint.rollback()
        await stored(name="late").save()
    assert await names(stored) == {"late"}


@pytest.mark.parametrize("read_first", [True, False])
async def test_a_savepoint_that_writes_first_is_undone_with_its_context(stored: Any, read_first: bool) -> None:
    """SQLite's driver begins at the first write, and the end of a savepoint outside a transaction commits it."""
    with pytest.raises(InvalidInput):
        async with context(actor=SYSTEM, org=None):
            if read_first:
                await stored.query().count()
            async with session().begin_nested():
                await stored(name="inside").save()
            await updated(stored)
    assert await names(stored) == set()


async def test_a_savepoint_covers_a_connection_taken_before_it(stored: Any) -> None:
    """SQLAlchemy sends SAVEPOINT only once the session is used inside the block, which a connection held before is not."""
    async with context(actor=SYSTEM, org=None):
        await stored(name="early").save()
        connection = await session().connection()
        with pytest.raises(DBAPIError):
            async with session().begin_nested():
                await connection.execute(sa.insert(stored.__table__).values(name="inside", n=1))
                await connection.execute(sa.insert(stored.__table__).values(name=SECRET, n=1))
        await stored(name="late").save()
    assert await names(stored) == {"early", "late"}


@pytest.mark.parametrize("within", [False, True], ids=["alone", "in-the-sessions-own"])
async def test_a_savepoint_opened_on_the_connection_undoes_only_itself(stored: Any, within: bool) -> None:
    async def tried() -> None:
        connection = await session().connection()
        with pytest.raises(DBAPIError):
            async with connection.begin_nested():
                await connection.execute(sa.insert(stored.__table__).values(name="inside", n=1))
                await connection.execute(sa.insert(stored.__table__).values(name=SECRET, n=1))

    async with context(actor=SYSTEM, org=None):
        await stored(name="early").save()
        if within:
            async with session().begin_nested():
                await tried()
                await stored(name="between").save()
        else:
            await tried()
        await stored(name="late").save()
    assert await names(stored) == ({"early", "between", "late"} if within else {"early", "late"})


async def test_sqlites_lock_wait_is_put_back_after_a_refused_lock(stored: Any, database: Database) -> None:
    """It is the pooled connection's setting, 0 for the `nowait` lock alone; a read-only context cannot change it."""
    if database.engine.dialect.name != "sqlite":
        pytest.skip("SQLite's busy timeout")

    async def wait() -> int:
        return int((await session().execute(sa.text("PRAGMA busy_timeout"))).scalar_one())

    async with context(actor=SYSTEM, org=None):
        before = await wait()
    ready, done = asyncio.Event(), asyncio.Event()

    async def holder() -> None:
        async with context(actor=SYSTEM, org=None):
            await stored(name="held").save()
            ready.set()
            await done.wait()

    task = asyncio.create_task(holder(), context=contextvars.Context())
    await ready.wait()
    connection: Any = None
    try:
        with pytest.raises(TransactionRolledBack):
            async with context(actor=SYSTEM, org=None):
                connection = await session().connection()
                driver = (await connection.get_raw_connection()).driver_connection
                with pytest.raises(DBAPIError):
                    await stored.query().for_update(nowait=True).first()
                assert not connection.invalidated
                cursor = await driver.execute("PRAGMA busy_timeout")
                assert (await cursor.fetchone())[0] == before != 0
                done.set()
    finally:
        done.set()
        await task
    with pytest.raises(ConfigurationError):
        async with open_context(
            actor=SYSTEM, org=None, via="internal", label="reader", defer_events=False, read_only=True, audit_writes=True
        ):
            await session().execute(sa.text("PRAGMA busy_timeout = 7"))


@pytest.mark.parametrize("write", ["update", "save"])
async def test_a_deadlock_in_a_savepoint_never_loses_earlier_work_unseen(
    stored: Any, database: Database, write: str
) -> None:
    """MySQL, MariaDB and SQL Server roll the whole transaction back at a deadlock, savepoints included: the context
    is finished. PostgreSQL keeps what came before the savepoint, and the context goes on."""
    if database.engine.dialect.name == "sqlite":
        pytest.skip("SQLite has one writer at a time: no deadlock between rows")
    ready, going = asyncio.Event(), asyncio.Event()

    async def other() -> None:
        async with context(actor=SYSTEM, org=None):
            for number in range(30):  # more to undo than the other side: the database picks that one to refuse
                session().add(stored(name=f"x{number}"))
            await session().flush()
            await stored.where(id=3).update(n=2)
            ready.set()
            await going.wait()
            await asyncio.sleep(0.5)  # the statement is on its way to a lock it cannot get
            await stored.where(id=2).update(n=2)

    task: asyncio.Task[None] | None = None
    seen: list[str] = []
    try:
        async with context(actor=SYSTEM, org=None):
            await stored(name="early").save()
            await stored.where(id=2).update(n=1)
            row = await stored.find_or_fail(3)
            task = asyncio.create_task(other(), context=contextvars.Context())
            await ready.wait()
            try:
                async with session().begin_nested():
                    going.set()
                    if write == "update":
                        await stored.where(id=3).update(n=1)
                    else:
                        row.n = 1
                        await row.save()
                seen.append("written")
            except (BastError, DBAPIError):
                seen.append("refused")
            await stored(name="late").save()
        seen.append("committed")
    except TransactionRolledBack:
        seen.append("rolled back")
    finally:
        if task is not None:
            await asyncio.wait([task])
    left = await names(stored) - {f"x{number}" for number in range(30)}
    if seen == ["written", "committed"]:
        pytest.fail("the other side was refused: this run proved nothing")
    postgres = database.engine.dialect.name == "postgresql"
    assert seen == ["refused", "committed" if postgres else "rolled back"]
    assert left == ({"early", "late"} if postgres else set())


# --- what the error says ---------------------------------------------------------------------------


@pytest.mark.parametrize("savepoint", [False, True])
async def test_the_error_chains_nothing_when_raised_beside_the_drivers_error(stored: Any, savepoint: bool) -> None:
    """In code run on the session itself (`run_sync`), Python would chain the error being handled."""

    def twice(sync: Session) -> None:
        clash = sa.insert(stored.__table__).values(name=SECRET, n=1)
        try:
            sync.execute(clash)
        except DBAPIError:
            sync.execute(clash)

    def in_a_savepoint(sync: Session) -> None:
        clash = sa.insert(stored.__table__).values(name=SECRET, n=1)
        try:
            with sync.begin_nested():
                sync.execute(clash)
        except DBAPIError:
            with sync.begin_nested():
                with pytest.raises(DBAPIError):
                    sync.execute(clash)

    with pytest.raises(TransactionRolledBack) as raised:
        async with context(actor=SYSTEM, org=None):
            await session().run_sync(in_a_savepoint if savepoint else twice)
    assert raised.value.__context__ is None and raised.value.__cause__ is None


@every_refusal
async def test_the_error_holds_no_stored_value(
    stored: Any, refused: Refused, caplog: pytest.LogCaptureFixture
) -> None:
    """Raised while the app handles the driver's own error, which quotes the row, it still chains nothing."""
    raised: list[TransactionRolledBack] = []
    with pytest.raises(TransactionRolledBack) as at_the_end:
        async with context(actor=SYSTEM, org=None):
            try:
                await refused(stored)
            except (BastError, DBAPIError):
                try:
                    await stored.query().count()
                except TransactionRolledBack as error:
                    raised.append(error)
                    logging.getLogger("test").exception("logged by the app")
    ended: TransactionRolledBack = at_the_end.value
    for error in (*raised, ended):
        assert [error.__cause__, error.__context__] == [None, None]
        assert SECRET not in "".join(traceback.format_exception_only(error)) + repr(error.__dict__)
        assert "INSERT" not in str(error)
    assert len(raised) == 1
    assert SECRET not in caplog.text


async def test_the_error_names_the_first_refusal(stored: Any) -> None:
    first: InvalidInput | None = None
    with pytest.raises(TransactionRolledBack) as raised:
        async with context(actor=SYSTEM, org=None):
            try:
                await updated(stored)
            except InvalidInput as error:
                first = error
    assert first is not None and first.database is not None
    assert (raised.value.code, raised.value.status) == ("internal_error", 500)
    assert raised.value.database == first.database


async def test_the_first_refusal_is_forgotten_with_its_savepoint(stored: Any) -> None:
    with pytest.raises(TransactionRolledBack) as raised:
        async with context(actor=SYSTEM, org=None):
            with pytest.raises(InvalidInput):
                async with session().begin_nested():
                    await updated(stored)
            with pytest.raises(DBAPIError):
                await wrong_sql(stored)
    assert raised.value.database is not None and raised.value.database.constraint is None
    assert raised.value.database.error in ("OperationalError", "ProgrammingError")


# --- actions ---------------------------------------------------------------------------------------


@pytest.fixture
async def app(thing: type[Any], tmp_path: Path, settings: Settings) -> AsyncIterator[Bast]:
    configured = settings.model_copy(update={"database_url": test_database_url(tmp_path)})
    built = Bast(features=("database", "audit"), settings=configured)
    try:
        await create_tables(built.database.engine)
        await seed(thing)
        yield built
    finally:
        await drop_tables(built.database.engine)
        await built.database.engine.dispose()


@pytest.mark.parametrize("refused", [saved_twice, updated, executed], ids=lambda f: f.__name__)
async def test_an_action_that_catches_a_refusal_fails_and_sends_no_event(
    app: Bast, thing: type[Any], refused: Refused
) -> None:
    seen: list[Any] = []

    @bast.on("rs.done")
    async def note(payload: Any) -> None:  # pyright: ignore[reportUnusedFunction]
        seen.append(payload)

    class RsAct(Action):
        """Save, catch a refusal and answer as if nothing happened."""

        name = "rs_act"
        policy = "public"

        async def handle(self, ctx: Context) -> str:
            await thing(name="early").save()
            ctx.emit("rs.done", 1)
            with pytest.raises((BastError, DBAPIError)):
                await refused(thing)
            return "fine"

    del RsAct
    with pytest.raises(TransactionRolledBack):
        await run_action(actions["rs_act"], {}, actor=SYSTEM, organization_id=None, via="internal")
    assert await names(thing) == set()
    assert seen == []
    async with context(actor=SYSTEM, org=None):
        [entry] = await AuditEntry.where(action="rs_act").get()
    assert (entry.outcome, entry.error) == ("failed", "TransactionRolledBack")


async def test_a_request_that_goes_on_with_a_held_connection_is_still_audited(
    thing: type[Any], tmp_path: Path, settings: Settings
) -> None:
    """The audit entry is written on the request's one connection, once the action's transaction has ended there."""

    class RsHeld(Action):
        """Catch every error, and try to write on the connection taken at the start."""

        name = "rs_held"
        policy = "public"
        path = "/rs/held"

        async def handle(self, ctx: Context) -> str:
            connection = await session().connection()
            for refused in (updated(thing), thing.query().count()):
                with pytest.raises(BastError):
                    await refused
            try:
                await connection.execute(sa.insert(thing.__table__).values(name="late", n=1))
            except TransactionRolledBack:
                pass
            return "fine"

    del RsHeld
    configured = settings.model_copy(update={"database_url": test_database_url(tmp_path)})
    built = Bast(features=("database", "audit"), settings=configured)
    try:
        await create_tables(built.database.engine)
        await seed(thing)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=built), base_url="http://test") as client:
            answer = await client.post("/api/rs/held", json={})
        assert (answer.status_code, answer.json()["error"]["code"]) == (500, "internal_error")
        assert await names(thing) == set()
        async with context(actor=SYSTEM, org=None):
            [entry] = await AuditEntry.where(action="rs_held").get()
        assert (entry.outcome, entry.error) == ("failed", "TransactionRolledBack")
    finally:
        await drop_tables(built.database.engine)
        await built.database.engine.dispose()
