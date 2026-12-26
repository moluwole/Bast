"""A cancelled SQLite statement never leaves the database locked, and the cancellation reaches the caller (17tnw2btraz).

A cancel closes the connection its statement ran on. SQLite keeps a closed connection, its transaction and its locks
while any cursor of it still has rows to give (`INSERT ... RETURNING`, an open SELECT), until Python frees that
cursor. So every close ends the cursors and rolls back first (`bast.database.sqlite`).

Each test uses a real file, in the default journal mode and in WAL, and writes and commits from a connection of its
own, with no wait. Garbage collection is
off, so a lock is never freed by luck.
"""

import asyncio
import gc
import logging
import sqlite3
import sys
import threading
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.pool import NullPool

from bast import SoftDelete, field, hooks
from bast._context import Context, context, system
from bast.database import Database
from bast.database.engine import create_engine
from bast.errors import InvalidInput
from bast.models import registry
from tests.conftest import ALL_FEATURES
from tests.models.test_query_lock import make_org
from tests.support.shop_models import Customer

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

SYSTEM = system("test")

Work = Callable[[AsyncConnection], Awaitable[None]]


@pytest.fixture(autouse=True)
def _no_garbage_collection() -> Iterator[None]:
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


@pytest.fixture(params=["delete", "wal"])
def journal(request: pytest.FixtureRequest) -> str:
    """The journal mode: SQLite's default, and WAL, where readers and a writer do not block each other."""
    return request.param


def set_journal(file: str, journal: str) -> None:
    """The file keeps the mode for every later connection."""
    conn = sqlite3.connect(file)
    assert conn.execute(f"PRAGMA journal_mode = {journal}").fetchone() == (journal,)
    conn.close()


@pytest.fixture
def path(tmp_path: Path, journal: str) -> str:
    file = str(tmp_path / "cancel.db")
    set_journal(file, journal)
    conn = sqlite3.connect(file)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)")
    conn.executemany("INSERT INTO t (v) VALUES (?)", [(n,) for n in range(200)])
    conn.commit()
    conn.close()
    return file


@asynccontextmanager
async def engine_on(path: str, **options: Any) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(f"sqlite+aiosqlite:///{path}", **options)
    try:
        yield engine
    finally:
        await asyncio.wait_for(engine.dispose(), timeout=10)


def can_write(path: str, table: str = "t") -> bool:
    """Whether another connection can write and commit at once. The commit matters: a reader left behind lets another
    connection write, and stops only its commit."""
    conn = sqlite3.connect(path, timeout=0)
    try:
        conn.execute(f"UPDATE {table} SET id = id WHERE id = (SELECT min(id) FROM {table})")
        conn.execute("PRAGMA user_version = 1")  # a change even when the table is empty
        conn.commit()
        return True
    except sqlite3.OperationalError as error:
        assert "locked" in str(error)
        return False
    finally:
        conn.close()


async def insert(conn: AsyncConnection) -> None:
    await conn.execute(text("INSERT INTO t (v) VALUES (1)"))


async def insert_returning(conn: AsyncConnection) -> None:
    await conn.execute(text("INSERT INTO t (v) VALUES (1) RETURNING id"))


async def bulk_returning(conn: AsyncConnection) -> None:
    await conn.execute(text("INSERT INTO t (v) SELECT v FROM t RETURNING id"))


async def savepoint(conn: AsyncConnection) -> None:
    await insert(conn)
    async with conn.begin_nested():
        await insert_returning(conn)


async def stream(conn: AsyncConnection) -> None:
    await insert(conn)
    async with conn.stream(text("SELECT * FROM t")) as rows:
        async for _ in rows:
            pass


WORK: list[Work] = [insert, insert_returning, bulk_returning, savepoint, stream]


async def cancelled(work: Callable[[], Awaitable[None]], *, turns: int, again: int | None) -> str:
    """How `work` ended, cancelled after `turns` turns of the event loop, and once more `again` turns later."""

    async def run() -> None:
        await work()

    task = asyncio.ensure_future(run())
    for _ in range(turns):
        await asyncio.sleep(0)
    task.cancel()
    if again is not None:
        for _ in range(again):
            await asyncio.sleep(0)
        task.cancel()
    await asyncio.wait({task}, timeout=20)
    assert task.done()
    if task.cancelled():
        return "cancelled"
    error = task.exception()
    return "finished" if error is None else type(error).__name__


async def closed_connections() -> None:
    """Wait for the close a second cancel left running."""
    for _ in range(500):
        if not left_behind():
            return
        await asyncio.sleep(0.01)


def left_behind() -> list[str]:
    """The tasks still closing a connection."""
    return [repr(task) for task in asyncio.all_tasks() if "_terminate_graceful_close" in repr(task)]


@pytest.mark.parametrize("again", [None, 0, 3], ids=["once", "twice", "twice-later"])
@pytest.mark.parametrize("work", [insert_returning, bulk_returning], ids=lambda work: work.__name__)
async def test_a_write_cancelled_while_it_waits_for_the_lock_never_keeps_it(
    path: str, work: Work, again: int | None
) -> None:
    holder = sqlite3.connect(path)
    holder.execute("BEGIN IMMEDIATE")
    sent = asyncio.Event()
    async with engine_on(path) as engine:

        def note(*_: Any) -> None:
            sent.set()

        event.listen(engine.sync_engine, "before_cursor_execute", note)

        async def write() -> None:
            async with engine.begin() as conn:
                await work(conn)

        task = asyncio.ensure_future(write())
        await asyncio.wait_for(sent.wait(), timeout=10)
        await asyncio.sleep(0.1)  # the statement is in SQLite's busy wait
        task.cancel()
        if again is not None:
            for _ in range(again):
                await asyncio.sleep(0)
            task.cancel()
        await asyncio.sleep(0.05)
        holder.rollback()
        holder.close()
        with pytest.raises(asyncio.CancelledError) as raised:
            await asyncio.wait_for(task, timeout=10)
        await closed_connections()
        assert left_behind() == []
        assert can_write(path)
        async with engine.begin() as conn:  # and Bast's own next write lands
            await asyncio.wait_for(insert(conn), timeout=2)
    assert raised.value is not None  # the error, whose traceback holds the cursor, was alive all along


@pytest.mark.parametrize("again", [None, 0, 1, 2, 3, 5])
@pytest.mark.parametrize("work", WORK, ids=lambda work: work.__name__)
async def test_a_write_cancelled_at_any_point_leaves_the_lock_free(path: str, work: Work, again: int | None) -> None:
    async with engine_on(path) as engine:

        async def write() -> None:
            async with engine.begin() as conn:
                await work(conn)

        seen: Counter[str] = Counter()
        for turns in range(0, 60, 2):
            ended = await cancelled(write, turns=turns, again=again)
            await closed_connections()
            assert left_behind() == []
            assert can_write(path), f"locked: {ended} after {turns} turns"
            seen[ended] += 1
    assert set(seen) <= {"cancelled", "finished"}, seen
    assert seen["cancelled"], "no cancel landed"


# The thread's answer finds the loop closed: aiosqlite raises in its (daemon) thread, as the process would be exiting.
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_second_cancel_does_not_stop_the_event_loop_from_closing(path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # aiosqlite's thread cannot answer a loop that has closed, and ends with that error. pytest would keep the error,
    # and with it the connection.
    monkeypatch.setattr(threading, "excepthook", lambda args: None)
    before = set(threading.enumerate())
    holder = sqlite3.connect(path, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")

    async def main() -> None:
        engine = create_engine(f"sqlite+aiosqlite:///{path}")

        async def write() -> None:
            async with engine.begin() as conn:
                await insert(conn)

        task = asyncio.ensure_future(write())
        await asyncio.sleep(0.2)
        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.wait({task}, timeout=5)  # the statement outlives the loop's work

    runner = threading.Thread(target=lambda: asyncio.run(main()), daemon=True)
    runner.start()
    runner.join(timeout=10)
    try:
        assert not runner.is_alive(), "asyncio.run never returned"
    finally:
        holder.rollback()
        holder.close()
        for thread in set(threading.enumerate()) - before:
            thread.join(timeout=10)
    gc.collect()  # that thread ended before it could close the connection, so only collecting it does
    assert can_write(path)


async def test_an_abandoned_connection_releases_the_lock_when_it_is_collected(path: str) -> None:
    async with engine_on(path) as engine:
        conn = await engine.connect()
        rows = await conn.stream(text("INSERT INTO t (v) SELECT v FROM t RETURNING id"))
        cursor = rows._real_result.cursor  # pyright: ignore  # kept alive, as a traceback would
        assert not can_write(path)
        with pytest.warns(Warning, match="garbage collector"):
            del conn, rows
            gc.collect()
        for _ in range(200):
            if can_write(path):
                break
            await asyncio.sleep(0.01)
        assert can_write(path)
        assert cursor is not None


@pytest.mark.parametrize("rows", ["INSERT INTO t (v) VALUES (1), (2) RETURNING id", "SELECT * FROM t"])
async def test_a_connection_closed_with_rows_unread_lets_another_write(path: str, rows: str) -> None:
    from bast.database.sqlite import CleanClose

    conn = sqlite3.connect(path, factory=CleanClose)
    conn.execute("INSERT INTO t (v) VALUES (1)")
    cursors = [conn.execute(rows), conn.cursor().execute("SELECT * FROM t")]
    assert [len(cursor.fetchmany(1)) for cursor in cursors] == [1, 1]
    conn.close()
    assert can_write(path)
    assert len(cursors) == 2  # alive all along


def test_a_connection_closed_after_an_executemany_with_rows_unread_lets_another_write(path: str) -> None:
    from bast.database.sqlite import CleanClose

    conn = sqlite3.connect(path, factory=CleanClose)
    cursor = conn.executemany("INSERT INTO t (v) VALUES (?), (5) RETURNING id", [(0,)])
    conn.close()
    assert can_write(path)
    assert cursor is not None  # alive all along


async def test_a_long_lived_connection_does_not_collect_the_cursors_it_has_finished_with(path: str) -> None:
    async with engine_on(path) as engine, engine.connect() as conn:
        raw: Any = (await conn.get_raw_connection()).driver_connection
        most = 0
        for _ in range(2000):
            await insert(conn)
            most = max(most, len(raw._connection._cursors))
    assert most <= 3


def test_cursors_freed_while_the_connection_walks_them_do_not_stop_the_close(path: str) -> None:
    from bast.database.sqlite import CleanClose

    cursors: list[sqlite3.Cursor] = []

    class FreesTheRest(sqlite3.Cursor):
        def close(self) -> None:
            cursors.clear()  # as garbage collection can, at any point of the walk
            super().close()

    conn = sqlite3.connect(path, factory=CleanClose)
    conn.execute("INSERT INTO t (v) VALUES (1)")
    cursors.extend(conn.cursor(FreesTheRest) for _ in range(50))
    conn.close()
    assert not cursors
    assert not conn._cursors
    assert can_write(path)


def test_cursors_freed_on_another_thread_while_the_connection_closes_do_not_stop_the_close(path: str) -> None:
    from bast.database.sqlite import CleanClose

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        for _ in range(200):
            conn = sqlite3.connect(path, factory=CleanClose, check_same_thread=False)
            conn.execute("INSERT INTO t (v) VALUES (1)")
            cursors = [conn.cursor() for _ in range(300)]
            freeing = threading.Thread(target=cursors.clear)
            freeing.start()
            conn.close()
            freeing.join()
            assert not conn._cursors
    finally:
        sys.setswitchinterval(interval)
    assert can_write(path)


def test_every_way_to_run_a_statement_on_the_connection_works_as_sqlite3s(path: str) -> None:
    from bast.database.sqlite import CleanClose

    conn = sqlite3.connect(path, factory=CleanClose)
    try:
        conn.executemany("INSERT INTO t (v) VALUES (?)", [(1000,), (1001,)])
        conn.executescript("INSERT INTO t (v) VALUES (1002); INSERT INTO t (v) VALUES (1003);")
        rows = conn.execute("SELECT v FROM t WHERE v >= ? ORDER BY v", (1000,)).fetchall()
        assert rows == [(1000,), (1001,), (1002,), (1003,)]
        conn.row_factory = sqlite3.Row
        assert conn.execute("SELECT v FROM t WHERE v = 1001").fetchone()["v"] == 1001
    finally:
        conn.close()


async def test_a_rollback_that_fails_still_closes_the_connection_and_raises_nothing(path: str) -> None:
    from bast.database.sqlite import CleanClose

    class Failing(CleanClose):
        def rollback(self) -> None:
            raise sqlite3.OperationalError("disk I/O error")

    conn = sqlite3.connect(path, factory=Failing)
    conn.close()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")


async def test_the_thread_of_a_connection_never_keeps_the_process_alive(path: str) -> None:
    """`Connection._thread` is aiosqlite's private name, read only by `bast.database.sqlite` (and SQLAlchemy). If this
    fails after an upgrade of aiosqlite, find the thread's new name and change it there."""
    probe = aiosqlite.Connection(lambda: sqlite3.connect(":memory:"), 64)
    assert isinstance(getattr(probe, "_thread", None), threading.Thread), "aiosqlite renamed Connection._thread"
    async with engine_on(path) as engine, engine.connect() as conn:
        raw: Any = (await conn.get_raw_connection()).driver_connection
        assert raw._thread.daemon is True


async def test_closing_a_connection_already_stopped_returns(path: str) -> None:
    from bast.database.sqlite import connect_sqlite

    conn = await connect_sqlite(path)
    conn.stop()
    await asyncio.wait_for(conn.close(), timeout=5)
    assert conn.stop() is None
    assert can_write(path)


async def test_an_in_memory_database_works(path: str) -> None:
    async with engine_on(":memory:") as engine:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)"))
            await insert_returning(conn)
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT count(*) FROM t"))).scalar_one() == 1


# An app's own connection settings are kept.


class AppConnection(sqlite3.Connection):
    """An app's own sqlite3 connection class."""


async def driver_connection(engine: AsyncEngine) -> Any:
    async with engine.connect() as conn:
        await conn.execute(text("SELECT count(*) FROM t"))
        return (await conn.get_raw_connection()).driver_connection


async def test_an_apps_connect_args_are_kept_and_not_changed(path: str) -> None:
    from bast.database.sqlite import SQLiteConnection

    connect_args = {"factory": AppConnection, "iter_chunk_size": 7, "timeout": 3}
    given = dict(connect_args)
    async with engine_on(path, connect_args=connect_args, poolclass=NullPool) as engine:
        async with engine.connect() as conn:
            raw: Any = (await conn.get_raw_connection()).driver_connection
            assert isinstance(raw, SQLiteConnection)
            assert isinstance(raw._connection, AppConnection)
            assert raw._iter_chunk_size == 7
            assert (await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar_one() == 3000
        assert isinstance(engine.pool, NullPool)
    assert connect_args == given


async def test_an_apps_own_creator_is_kept(path: str) -> None:
    from sqlalchemy.dialects.sqlite.aiosqlite import AsyncAdapt_aiosqlite_connection
    from sqlalchemy.util import await_only

    from bast.database.sqlite import SQLiteConnection

    async def create(*_: Any, **__: Any) -> aiosqlite.Connection:
        return await aiosqlite.connect(path)

    def create_sync() -> Any:
        return AsyncAdapt_aiosqlite_connection(aiosqlite, await_only(create()))

    options: dict[str, Any]
    for options in (
        {"async_creator": create},
        {"connect_args": {"async_creator_fn": create}},
        {"creator": create_sync},
    ):
        async with engine_on(path, **options) as engine:
            raw = await driver_connection(engine)
            assert type(raw) is aiosqlite.Connection
            assert not isinstance(raw, SQLiteConnection)


# Through Bast's contexts.


def _file_of(database: Database) -> str:
    if database.engine.dialect.name != "sqlite":
        pytest.skip("SQLite's database write lock")
    file = database.engine.url.database
    assert file is not None
    return file


async def test_a_save_cancelled_at_any_point_ends_as_a_cancellation_and_leaves_the_lock_free(
    database: Database, journal: str
) -> None:
    file = _file_of(database)
    set_journal(file, journal)
    org = await make_org("one")

    async def save() -> None:
        async with context(actor=SYSTEM, org=org):
            await Customer(name="Ada", email="ada@example.com").save()

    async def save_locked() -> None:
        async with context(actor=SYSTEM, org=org):
            await Customer.where(name="Ada").for_update().get()
            await Customer(name="Grace", email="grace@example.com").save()

    seen: Counter[str] = Counter()
    for work in (save, save_locked):
        for turns in range(0, 70, 2):
            before = asyncio.all_tasks()
            ended = await cancelled(work, turns=turns, again=None)
            if writing := asyncio.all_tasks() - before:  # an audit entry, shielded from the cancel: it holds the lock
                await asyncio.wait(writing, timeout=10)
            assert ended in ("cancelled", "finished"), f"after {turns} turns"
            assert can_write(file, "customers"), f"locked: {ended} after {turns} turns"
            seen[ended] += 1
    assert seen["cancelled"], "no cancel landed"


@pytest.mark.serial  # waits on a deadline
async def test_a_deadline_that_passes_while_a_save_waits_for_the_lock_is_a_timeout(database: Database) -> None:
    file = _file_of(database)
    org = await make_org("one")
    holder = sqlite3.connect(file)
    holder.execute("BEGIN IMMEDIATE")
    asyncio.get_running_loop().call_later(0.6, holder.rollback)
    try:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.2):
                async with context(actor=SYSTEM, org=org):
                    await Customer(name="Ada", email="ada@example.com").save()
        assert can_write(file, "customers")
        async with context(actor=SYSTEM, org=org):
            assert await Customer.where(name="Ada").count() == 0
    finally:
        holder.close()


@pytest.fixture
def hooked() -> Iterator[type[Any]]:
    """A soft-delete model whose hook writes, so its flip runs in a savepoint. Declared before `database`, so its
    tables are created with the rest."""
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class CancelNote(SoftDelete):
            text: str = field(max_length=20)

            class Meta:
                global_model = True

        class CancelHooked(SoftDelete):
            name: str = field(max_length=20)

            class Meta:
                global_model = True

            async def _bast_soft_deleted(self, ctx: Context) -> None:
                await CancelNote(text="from the hook").save()
                await CancelNote.where(text="from the hook").get()

        registry.configure(features=frozenset(ALL_FEATURES))
        yield CancelHooked


async def test_a_save_in_a_savepoint_cancelled_at_any_point_ends_as_a_cancellation(
    hooked: type[Any], database: Database, journal: str
) -> None:
    file = _file_of(database)
    set_journal(file, journal)
    async with context(actor=SYSTEM, org=None):
        thing = hooked(name="a")
        await thing.save()
        thing_id = thing.id

    async def flip() -> None:
        async with context(actor=SYSTEM, org=None):
            await (await hooked.with_deleted().where(id=thing_id).first_or_fail()).soft_delete()
            raise InvalidInput("so that every turn finds it live")

    seen: Counter[str] = Counter()
    for turns in range(100):
        before = asyncio.all_tasks()
        ended = await cancelled(flip, turns=turns, again=None)
        if writing := asyncio.all_tasks() - before:
            await asyncio.wait(writing, timeout=10)
        assert ended in ("cancelled", "InvalidInput"), f"{ended} after {turns} turns"
        assert can_write(file, hooked.__table__.name), f"locked: {ended} after {turns} turns"
        seen[ended] += 1
    assert seen["cancelled"], "no cancel landed"


@pytest.mark.serial  # waits on a deadline
@pytest.mark.parametrize("at", ["driver", "hook"])
async def test_a_deadline_caught_inside_the_context_commits_only_when_the_connection_survived(
    hooked: type[Any], database: Database, at: str
) -> None:
    """Cancelled inside the driver, the save took the context's connection with it: the context cannot commit.
    Cancelled in the hook's own code, only the savepoint is taken back, as for an error the hook raises."""
    file = _file_of(database)
    async with context(actor=SYSTEM, org=None):
        thing = hooked(name="a")
        await thing.save()
        thing_id = thing.id

    async def wait_in_the_hook(self: Any, ctx: Context) -> None:
        await asyncio.Event().wait()

    async def cancel_in_the_driver(self: Any, ctx: Context) -> None:
        task = asyncio.current_task()
        assert task is not None
        asyncio.get_running_loop().call_soon(task.cancel)
        await hooked.where(name="a").get()

    hooked._bast_soft_deleted = wait_in_the_hook if at == "hook" else cancel_in_the_driver

    async def flip_and_go_on() -> None:
        async with context(actor=SYSTEM, org=None):
            await hooked(name="kept").save()
            record = await hooked.find_or_fail(thing_id)
            try:
                async with asyncio.timeout(0.2):
                    await record.soft_delete()
            except (TimeoutError, asyncio.CancelledError):
                pass

    if at == "driver":
        with pytest.raises(PendingRollbackError):
            await flip_and_go_on()
    else:
        await flip_and_go_on()
    async with context(actor=SYSTEM, org=None):
        names = sorted(record.name for record in await hooked.where(is_deleted=False).get())
    assert names == (["a"] if at == "driver" else ["a", "kept"])
    assert can_write(file, hooked.__table__.name)


class _Unwritable:
    """An audit sink that cannot write."""

    async def record(self, entry: Any) -> None:
        raise ConnectionError("the audit log is down")


def break_the_audit() -> None:
    sink: Any = _Unwritable()
    hooks.install(replace(hooks.get_hooks(), audit=sink))  # the `database` fixture puts the hooks back


@pytest.mark.usefixtures("database")
async def test_a_failed_audit_write_never_replaces_a_cancellation(caplog: pytest.LogCaptureFixture) -> None:
    org = await make_org("one")
    break_the_audit()
    wrote = asyncio.Event()

    async def save() -> None:
        async with context(actor=SYSTEM, org=org, label="nightly-import"):
            await Customer(name="Ada", email="ada@example.com").save()
            wrote.set()
            await asyncio.Event().wait()

    task = asyncio.ensure_future(save())
    await asyncio.wait_for(wrote.wait(), timeout=10)
    with caplog.at_level(logging.ERROR, logger="bast.database"):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert [r.getMessage() for r in caplog.records] == [
        f"Could not audit the cancelled context 'nightly-import' (organization {org}); CancelledError propagates"
    ]


@pytest.mark.usefixtures("database")
async def test_a_failed_audit_write_still_surfaces_after_an_ordinary_error() -> None:
    org = await make_org("one")
    break_the_audit()
    with pytest.raises(ConnectionError, match="audit log is down"):
        async with context(actor=SYSTEM, org=org):
            await Customer(name="Ada", email="ada@example.com").save()
            raise InvalidInput("no")
