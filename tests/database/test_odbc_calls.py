"""The calls of one ODBC connection run one after the other, also when the call that waits for one is cancelled
(17tnw2bwgre). Needs no server: `Odbc` stands in for pyodbc, and `Connection` for aioodbc, which hands every call to its
executor and stops waiting when it is cancelled."""

import asyncio
import contextlib
import gc
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import AsyncGenerator, Callable, Iterator
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.connectors.aioodbc import AsyncAdapt_aioodbc_connection
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.util.concurrency import greenlet_spawn

from bast.database import odbc
from bast.database.odbc import OdbcThreads


class Odbc:
    """A stand-in for pyodbc: what ran, whether two calls of one connection overlapped, and statements that wait."""

    class Error(Exception): ...

    class OperationalError(Error): ...

    class ProgrammingError(Error): ...

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.overlaps: list[str] = []
        self.stops: list[str | None] = []
        """What ran each time the server was asked to stop."""
        self.answers = True
        """Whether the server stops a statement when asked."""
        self.asked: Callable[[], None] = lambda: None
        """Runs in each request to stop, before it reaches the server."""
        self.freed_on: list[str] = []
        """The thread each cursor was freed on."""
        self.deaf_for = 0
        """How many requests to stop come too early to matter."""
        self.hanging: set[str] = set()
        """The other calls that hang (`close`, `commit`, `cursor.close`)."""
        self.release = threading.Event()
        self.started = threading.Event()
        self.connections: list[OdbcConnection] = []

    def connect(self, dsn: str) -> "OdbcConnection":
        if "connect" in self.hanging:
            self.started.set()
            self.release.wait(20)
        connection = OdbcConnection(self)
        self.connections.append(connection)
        return connection


class OdbcConnection:
    def __init__(self, server: Odbc) -> None:
        self.server = server
        self.running: str | None = None
        self.closed = False
        self.settings: dict[str, Any] = {}

    def run(self, name: str, work: Callable[[], Any] = lambda: None) -> Any:
        if self.running is not None:
            self.server.overlaps.append(f"{name} during {self.running}")
        self.running = name
        self.server.calls.append(name)
        try:
            if name in self.server.hanging:
                self.server.started.set()
                self.server.release.wait(20)
            return work()
        finally:
            self.running = None

    def cursor(self) -> "OdbcCursor":
        return OdbcCursor(self)

    def add_output_converter(self, kind: int, function: Callable[..., Any]) -> None:
        time.sleep(0.05)  # long enough to be caught in the middle of
        self.run("converter")

    def commit(self) -> None:
        self.run("commit")

    def rollback(self) -> None:
        self.run("rollback")

    def close(self) -> None:
        self.run("close")
        self.closed = True

    @property
    def timeout(self) -> int:
        return self.settings.get("timeout", 0)

    @timeout.setter
    def timeout(self, value: int) -> None:
        self.run("timeout")
        self.settings["timeout"] = value

    @property
    def autocommit(self) -> bool:
        return self.settings.get("autocommit", False)

    @autocommit.setter
    def autocommit(self, value: bool) -> None:
        self.run("autocommit")
        self.settings["autocommit"] = value


class OdbcCursor:
    def __init__(self, connection: OdbcConnection) -> None:
        self.connection = connection
        self.stopped = threading.Event()

    def execute(self, sql: str) -> str:
        def work() -> str:
            if sql.startswith("wait"):
                self.connection.server.started.set()
                until = time.monotonic() + 20
                while time.monotonic() < until and not self.stopped.is_set():
                    if self.connection.server.release.wait(0.005):
                        break
            return sql

        return self.connection.run(sql, work)

    def __del__(self) -> None:
        self.connection.server.freed_on.append(threading.current_thread().name)

    def cancel(self) -> None:
        server = self.connection.server
        server.asked()
        server.stops.append(self.connection.running)
        if server.deaf_for:
            server.deaf_for -= 1
        elif server.answers:
            self.stopped.set()

    def close(self) -> None:
        self.connection.run("cursor.close")


class Connection:
    """aioodbc's connection, as far as Bast meets it (0.5.0)."""

    def __init__(self, executor: Any, driver: Any) -> None:
        self._executor = executor
        self._conn: Any = driver

    def execute(self, func: Callable[..., Any], *args: Any) -> "asyncio.Future[Any]":
        return asyncio.get_running_loop().run_in_executor(self._executor, partial(func, *args))

    @property
    def closed(self) -> bool:
        return not self._conn

    async def commit(self) -> None:
        await self.execute(self._conn.commit)

    async def close(self) -> None:
        if not self._conn:
            return
        await self.execute(self._conn.close)
        self._conn = None

    def __del__(self) -> None:
        if not self.closed:
            self._conn.close()


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Odbc]:
    server = Odbc()

    async def connect(*, dsn: str, executor: Any) -> Connection:
        driver = await asyncio.get_running_loop().run_in_executor(executor, partial(server.connect, dsn))
        return Connection(executor, driver)

    monkeypatch.setitem(sys.modules, "pyodbc", server)
    monkeypatch.setitem(sys.modules, "aioodbc", SimpleNamespace(connect=connect))
    yield server
    server.release.set()


@pytest.fixture
async def threads(server: Odbc) -> AsyncGenerator[OdbcThreads]:
    threads = OdbcThreads(3, wait=0.2)
    yield threads
    server.release.set()
    threads.shutdown()
    await until(lambda: not names())


def names() -> list[str]:
    return [thread.name for thread in threading.enumerate() if thread.name.startswith("bast-odbc")]


async def until(true: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not true():
            await asyncio.sleep(0.005)


async def cancelled_in(connection: Connection, server: Odbc, func: Callable[..., Any], *args: Any) -> None:
    """Cancel the task that waits for `func`, once `func` runs on its thread."""
    server.started.clear()

    async def wait() -> None:
        await connection.execute(func, *args)

    task = asyncio.create_task(wait())
    await until(server.started.is_set)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_close_waits_for_the_statement_that_was_cancelled(server: Odbc, threads: OdbcThreads) -> None:
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    await connection.close()
    assert server.calls == ["wait", "close"] and server.overlaps == []
    assert server.stops == ["wait"]
    await until(lambda: not names())  # its thread went with it


async def test_every_clean_up_call_waits_for_the_statement(server: Odbc, threads: OdbcThreads) -> None:
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    await connection.execute(cursor.close)
    await connection.execute(connection._conn.rollback)
    await connection.close()
    assert server.calls == ["wait", "cursor.close", "rollback", "close"] and server.overlaps == []


async def test_a_close_that_is_cancelled_too_still_happens(server: Odbc, threads: OdbcThreads) -> None:
    server.answers = False
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    closing = asyncio.create_task(connection.close())
    await asyncio.sleep(0)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert connection._conn.lost and server.calls == ["wait"]  # nothing else can be asked of it
    server.release.set()
    await until(lambda: server.connections[0].closed)
    assert server.calls == ["wait", "close"] and server.overlaps == []


async def test_a_connection_python_collects_is_closed_after_its_statement(server: Odbc, threads: OdbcThreads) -> None:
    server.answers = False
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    del connection
    gc.collect()
    assert server.calls == ["wait"]
    server.release.set()
    await until(lambda: server.connections[0].closed)
    assert server.calls == ["wait", "close"] and server.overlaps == []


@pytest.mark.parametrize("setting", ["timeout", "autocommit"])
async def test_a_setting_is_refused_while_a_statement_runs(server: Odbc, threads: OdbcThreads, setting: str) -> None:
    server.answers = False
    connection = await threads.connect(dsn="x")
    setattr(connection._conn, setting, 1)
    assert getattr(connection._conn, setting) == 1
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    with pytest.raises(Odbc.ProgrammingError, match="still running"):
        setattr(connection._conn, setting, 0)
    assert server.overlaps == [] and getattr(connection._conn, setting) == 1


async def test_a_setting_after_a_converter_nobody_waited_for(server: Odbc, threads: OdbcThreads) -> None:
    """SQLAlchemy adds its converter to each new connection without waiting, and may set `autocommit` right after."""
    connection = await threads.connect(dsn="x")
    connection.execute(connection._conn.add_output_converter, -155, str)
    connection._conn.autocommit = True
    assert server.calls == ["converter", "autocommit"] and server.overlaps == []


async def test_a_converter_waits_for_a_statement_that_runs(server: Odbc, threads: OdbcThreads) -> None:
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    statement = connection.execute(cursor.execute, "wait")
    await until(server.started.is_set)
    adding = connection.execute(connection._conn.add_output_converter, -155, str)
    server.release.set()
    await asyncio.gather(statement, adding)
    assert server.calls == ["wait", "converter"] and server.overlaps == []


async def test_a_request_to_stop_that_came_too_early_is_sent_again(server: Odbc, threads: OdbcThreads) -> None:
    server.deaf_for = 2
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    await connection.close()
    assert server.stops == ["wait"] * 3


async def test_a_later_statement_is_never_stopped(server: Odbc, threads: OdbcThreads) -> None:
    connection = await threads.connect(dsn="x")
    for turn in range(50):
        cursor = await connection.execute(connection._conn.cursor)
        await cancelled_in(connection, server, cursor.execute, f"wait {turn}")
        assert await connection.execute(cursor.execute, "next") == "next"
    assert set(server.stops) == {f"wait {turn}" for turn in range(50)} and server.overlaps == []


async def test_a_request_to_stop_that_is_slow_reaches_no_later_statement(server: Odbc, threads: OdbcThreads) -> None:
    """The statement ends while the request is on its way: the next one starts only once the request has arrived."""
    asked, go = threading.Event(), threading.Event()

    def slow() -> None:
        asked.set()
        go.wait(10)

    server.asked = slow
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    second = connection.execute(cursor.execute, "wait for the second")
    await until(asked.is_set)
    server.release.set()  # the first statement ends by itself
    await until(lambda: server.connections[0].running != "wait")
    await asyncio.sleep(0.1)
    assert server.calls == ["wait"]
    go.set()
    await second
    assert "wait for the second" not in server.stops


async def test_a_request_to_stop_that_comes_too_late_is_not_sent(
    server: Odbc, threads: OdbcThreads, monkeypatch: pytest.MonkeyPatch
) -> None:
    go, gone = threading.Event(), threading.Event()
    stop = odbc._Calls._stop  # pyright: ignore[reportPrivateUsage]

    def late(*args: Any) -> None:
        go.wait(10)
        stop(*args)
        gone.set()

    monkeypatch.setattr(odbc._Calls, "_stop", late)  # pyright: ignore[reportPrivateUsage]
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    server.release.set()
    await until(lambda: server.connections[0].running is None)
    server.release.clear()
    server.started.clear()
    second = connection.execute(cursor.execute, "wait for the second")
    await until(server.started.is_set)
    go.set()
    await until(gone.is_set)
    assert server.stops == []
    server.release.set()
    await second


async def test_a_server_that_does_not_answer_is_not_asked_for_ever(
    server: Odbc, threads: OdbcThreads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(odbc, "STOP_GRACE", 0.1)
    server.answers = False
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    await until(lambda: "bast-odbc-stop" not in names())
    assert server.stops and server.connections[0].running == "wait"


async def test_a_cancelled_cursor_is_freed_on_the_thread_of_its_connection(server: Odbc, threads: OdbcThreads) -> None:
    """Freeing one is a driver call too."""
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    del cursor
    gc.collect()
    await connection.execute(connection._conn.rollback)
    assert server.freed_on == []
    await until(lambda: "bast-odbc-stop" not in names())  # it holds the cursor too: freed after the close, it calls no driver
    await connection.close()
    await until(lambda: server.freed_on == ["bast-odbc"])


async def test_a_call_has_left_the_queue_when_its_waiter_goes_on(
    server: Odbc, threads: OdbcThreads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Or a setting made right after a statement would be refused, as if the statement still ran."""
    queued: list[bool] = []
    answer = odbc._Call.answer  # pyright: ignore[reportPrivateUsage]

    def noted(call: Any, *args: Any) -> None:
        queued.append(call in call.calls._waiting)
        answer(call, *args)

    monkeypatch.setattr(odbc._Call, "answer", noted)  # pyright: ignore[reportPrivateUsage]
    connection = await threads.connect(dsn="x")
    await connection.execute(connection._conn.commit)
    assert queued == [False, False]


@pytest.mark.parametrize("name", ["commit", "rollback", "close", "cursor.close"])
async def test_nothing_but_a_statement_is_stopped(server: Odbc, threads: OdbcThreads, name: str) -> None:
    server.hanging = {name}
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.close if name == "cursor.close" else getattr(connection._conn, name))
    await asyncio.sleep(0.1)
    assert server.stops == []


async def test_a_statement_cancelled_before_it_starts_is_never_sent(server: Odbc, threads: OdbcThreads) -> None:
    server.answers = False
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    queued = connection.execute(cursor.execute, "second")
    queued.cancel()
    await asyncio.sleep(0.01)
    server.release.set()
    await connection.close()
    assert server.calls == ["wait", "close"]


async def test_all_the_waits_after_a_cancel_share_one_limit(
    server: Odbc, threads: OdbcThreads, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(odbc, "STOP_GRACE", 0.3)
    server.answers = False
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    began = time.monotonic()
    await connection.execute(cursor.close)
    with pytest.raises(Odbc.OperationalError) as refused:
        await connection.execute(connection._conn.commit)
    await connection.close()
    assert time.monotonic() - began < 0.6
    assert refused.value.args[0] == "08S01"  # SQLAlchemy takes the connection for lost
    assert connection.closed and server.calls == ["wait"]
    assert "did not stop" in caplog.text
    server.release.set()
    await until(lambda: server.connections[0].closed)
    assert "commit" not in server.calls and server.overlaps == []


async def test_a_clean_up_that_hangs_after_the_statement_stopped_has_the_same_limit(
    server: Odbc, threads: OdbcThreads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(odbc, "STOP_GRACE", 0.2)
    server.hanging = {"rollback"}
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    async with asyncio.timeout(5):
        await connection.execute(connection._conn.rollback)
    assert connection._executor.overdue


async def test_cancelling_again_does_not_make_the_limit_longer(
    server: Odbc, threads: OdbcThreads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(odbc, "STOP_GRACE", 0.2)
    server.answers = False
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    for _ in range(40):  # 2 seconds, each step far shorter than the limit
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(0.05):
                await connection.execute(connection._conn.rollback)
        if connection._executor.overdue:
            return
    pytest.fail("each cancel started a new limit")


async def test_a_commit_on_a_connection_that_was_given_up_is_refused(
    server: Odbc, threads: OdbcThreads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through SQLAlchemy's own connection, whose commit does nothing on one that says it is closed: the call would be
    answered as saved."""
    monkeypatch.setattr(odbc, "STOP_GRACE", 0.05)
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    server.hanging = {"cursor.close"}
    await cancelled_in(connection, server, cursor.close)
    await until(lambda: connection._executor.overdue)
    adapted = AsyncAdapt_aioodbc_connection(server, connection)  # pyright: ignore[reportArgumentType]
    with pytest.raises(Odbc.OperationalError) as refused:
        await greenlet_spawn(adapted.commit)
    assert refused.value.args[0] == "08S01"
    await greenlet_spawn(adapted.close)
    assert connection.closed
    server.release.set()
    await until(lambda: server.connections[0].closed)
    assert server.calls == ["cursor.close", "close"] and server.overlaps == []


async def test_the_limit_of_a_cancelled_call_does_not_cut_off_the_next_one(
    server: Odbc, threads: OdbcThreads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A commit that waited behind a cancelled call has all the time it needs once it runs."""
    monkeypatch.setattr(odbc, "STOP_GRACE", 0.4)
    committing, saved = threading.Event(), threading.Event()

    def commit(connection: OdbcConnection) -> None:
        def work() -> None:
            committing.set()
            saved.wait(10)

        connection.run("commit", work)

    monkeypatch.setattr(OdbcConnection, "commit", commit)
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    server.hanging = {"cursor.close"}
    await cancelled_in(connection, server, cursor.close)
    waiting = connection.execute(connection._conn.commit)
    server.release.set()
    await until(committing.is_set)
    await asyncio.sleep(0.6)  # past the limit
    assert not waiting.done()
    saved.set()
    await waiting
    await connection.close()
    assert server.calls == ["cursor.close", "commit", "close"]


def test_a_block_inside_one_that_does_not_wait_does_not_wait_either() -> None:
    with odbc.without_waiting():
        with odbc.without_waiting(False):
            assert not odbc.waits()
    assert odbc.waits()


async def test_a_clean_up_nobody_waits_for_ends_at_once(server: Odbc, threads: OdbcThreads) -> None:
    """A refused call with follow-ups, cancelled in its rollback: it goes on at once, and the connection is closed on its
    thread, after the rollback."""
    connection = await threads.connect(dsn="x")
    server.hanging.add("rollback")
    with odbc.without_waiting():
        await cancelled_in(connection, server, connection._conn.rollback)
        async with asyncio.timeout(1):
            await connection.close()
    assert server.calls == ["rollback"]
    server.release.set()
    await until(lambda: server.connections[0].closed)
    assert server.calls == ["rollback", "close"] and server.overlaps == []


@pytest.mark.parametrize("rolls_back", [True, False])
async def test_a_clean_up_nobody_waits_for_still_asks_the_statement_to_stop(
    server: Odbc, threads: OdbcThreads, rolls_back: bool
) -> None:
    server.answers = False
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    with odbc.without_waiting():
        async with asyncio.timeout(1):
            if rolls_back:
                await connection.execute(connection._conn.rollback)
            await connection.close()
    await until(lambda: bool(server.stops))
    server.answers = True  # asked again, although the call has gone on
    await until(lambda: server.connections[0].closed)
    assert set(server.stops) == {"wait"} and server.overlaps == [] and server.calls == ["wait", "close"]


async def test_a_connection_can_be_used_again_after_its_statement_stopped(
    server: Odbc, threads: OdbcThreads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(odbc, "STOP_GRACE", 0.1)
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    await until(lambda: server.connections[0].running is None)
    server.answers = False
    second = connection.execute((await connection.execute(connection._conn.cursor)).execute, "wait again")
    await asyncio.sleep(0.3)  # past the first statement's limit, which is not this one's
    server.release.set()
    assert await second == "wait again"


async def test_a_new_connection_is_refused_in_time_when_every_thread_hangs(
    server: Odbc, threads: OdbcThreads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(odbc, "STOP_GRACE", 0.05)
    server.answers = False
    healthy = await threads.connect(dsn="x")
    for _ in range(2):
        connection = await threads.connect(dsn="x")
        cursor = await connection.execute(connection._conn.cursor)
        await cancelled_in(connection, server, cursor.execute, "wait")
        await connection.close()
    with pytest.raises(PoolTimeout, match="2 of its 3 threads"):
        await threads.connect(dsn="x")
    await healthy.execute(healthy._conn.commit)  # an open connection always has its thread
    waiting = asyncio.create_task(threads.connect(dsn="x"))
    await asyncio.sleep(0.01)
    server.release.set()
    await (await waiting).close()  # as soon as one ends, the next gets its thread
    await healthy.close()


async def test_a_wait_for_a_thread_that_is_cancelled_loses_none(server: Odbc, threads: OdbcThreads) -> None:
    held = [await threads.connect(dsn="x") for _ in range(3)]
    waiting = asyncio.create_task(threads.connect(dsn="x"))
    await asyncio.sleep(0.01)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    for connection in held:
        await connection.close()
    held = [await threads.connect(dsn="x") for _ in range(3)]
    for connection in held:
        await connection.close()


async def test_a_wait_that_ends_leaves_nothing_behind(server: Odbc, threads: OdbcThreads) -> None:
    held = [await threads.connect(dsn="x") for _ in range(3)]
    for _ in range(3):
        waiting = asyncio.create_task(threads.connect(dsn="x"))
        await asyncio.sleep(0.01)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    with pytest.raises(PoolTimeout):
        await threads.connect(dsn="x")
    assert not threads._waiting  # pyright: ignore[reportPrivateUsage]
    for connection in held:
        await connection.close()


async def test_a_thread_given_to_a_wait_that_just_ended_goes_back(server: Odbc, threads: OdbcThreads) -> None:
    held = [await threads.connect(dsn="x") for _ in range(3)]
    waiting = asyncio.create_task(threads.connect(dsn="x"))
    await asyncio.sleep(0.01)
    threads.ended(held[0]._executor)  # its place goes to the one that waits,
    waiting.cancel()  # which is cancelled before it can run again
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert len(threads._open) == 2  # pyright: ignore[reportPrivateUsage]
    for connection in held:
        await connection.close()


@pytest.fixture
def no_new_threads(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The names no thread can start with for now: what a machine at its limit does."""
    refused: set[str] = set()
    start = threading.Thread.start

    def limited(thread: threading.Thread) -> None:
        if thread.name in refused:
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", limited)
    return refused


async def test_connects_that_got_no_thread_do_not_use_up_the_places(
    server: Odbc, threads: OdbcThreads, no_new_threads: set[str]
) -> None:
    no_new_threads.add("bast-odbc")
    for _ in range(5):
        with pytest.raises(RuntimeError, match="new thread"):
            await threads.connect(dsn="x")
    no_new_threads.clear()
    for connection in [await threads.connect(dsn="x") for _ in range(3)]:
        await connection.close()


async def test_a_close_that_gets_no_thread_still_closes(
    server: Odbc, threads: OdbcThreads, no_new_threads: set[str]
) -> None:
    connection = await threads.connect(dsn="x")
    threads.shutdown()
    await until(lambda: not names())
    no_new_threads.add("bast-odbc")
    await connection.close()
    assert server.connections[0].closed and not threads._open  # pyright: ignore[reportPrivateUsage]


async def test_a_request_to_stop_that_got_no_thread_is_sent_later(
    server: Odbc, threads: OdbcThreads, no_new_threads: set[str]
) -> None:
    no_new_threads.add("bast-odbc-stop")
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await cancelled_in(connection, server, cursor.execute, "wait")
    assert server.stops == []
    no_new_threads.clear()
    await connection.close()
    assert server.stops == ["wait"]


async def test_a_connect_that_is_cancelled_is_closed_once_it_is_made(server: Odbc, threads: OdbcThreads) -> None:
    server.hanging = {"connect"}
    connecting = asyncio.create_task(threads.connect(dsn="x"))
    await until(server.started.is_set)
    connecting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await connecting
    server.release.set()
    await until(lambda: bool(server.connections) and server.connections[0].closed)
    await until(lambda: not names())


async def test_a_failed_connect_gives_its_thread_back(
    server: Odbc, threads: OdbcThreads, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(dsn: str) -> OdbcConnection:
        raise Odbc.OperationalError("28000", "refused")

    with monkeypatch.context() as patched:
        patched.setattr(server, "connect", refuse)
        for _ in range(5):
            with pytest.raises(Odbc.OperationalError, match="refused"):
                await threads.connect(dsn="x")
    await (await threads.connect(dsn="x")).close()


@pytest.mark.parametrize("hangs", [True, False])
def test_a_process_ends_with_a_connection_still_open(hangs: bool) -> None:
    code = """
        import asyncio, sys, threading
        from functools import partial
        from types import SimpleNamespace
        from bast.database.odbc import OdbcThreads

        class Connection:
            def __init__(self, driver):
                self._conn = driver
            def __del__(self):
                if self._conn:
                    self._conn.close()

        started = threading.Event()

        class Cursor:
            def execute(self):
                started.set()
                if HANGS:
                    threading.Event().wait()
            def cancel(self): ...

        class Driver:
            cursor = Cursor
            def close(self): ...

        async def connect(*, executor):
            return executor, Connection(await asyncio.get_running_loop().run_in_executor(executor, Driver))

        sys.modules["pyodbc"] = SimpleNamespace()
        sys.modules["aioodbc"] = SimpleNamespace(connect=connect)

        async def main():
            global connection
            loop = asyncio.get_running_loop()
            executor, connection = await OdbcThreads(2, wait=1).connect()
            cursor = await loop.run_in_executor(executor, connection._conn.cursor)
            hung = loop.run_in_executor(executor, cursor.execute)
            while not started.is_set():
                await asyncio.sleep(0.01)
            hung.cancel()

        asyncio.run(main())
        print("ended")
    """
    done = subprocess.run([sys.executable, "-c", textwrap.dedent(code).replace("HANGS", str(hangs))], capture_output=True, text=True, timeout=30)
    assert (done.returncode, done.stdout, done.stderr) == (0, "ended\n", "")


async def test_a_call_after_the_close_leaves_no_thread_behind(server: Odbc, threads: OdbcThreads) -> None:
    """A cancelled cursor's own clean-up can come after its connection was closed."""
    connection = await threads.connect(dsn="x")
    cursor = await connection.execute(connection._conn.cursor)
    await connection.close()
    await until(lambda: not names())
    await connection.execute(cursor.close)
    await until(lambda: not names())


async def test_threads_end_with_their_engine_and_come_back_on_use(server: Odbc, threads: OdbcThreads) -> None:
    connection = await threads.connect(dsn="x")
    assert names() == ["bast-odbc"]
    threads.shutdown()
    await until(lambda: not names())
    await connection.execute(connection._conn.commit)  # an engine used again after its dispose
    await connection.close()
    assert server.calls == ["commit", "close"]


async def test_a_connection_collected_in_the_middle_of_its_own_call_is_closed_after_it(
    server: Odbc, threads: OdbcThreads
) -> None:
    """Python may collect it on any thread, also on the connection's own, while a fetch runs a converter there."""
    connection = await threads.connect(dsn="x")
    driver = server.connections[0]
    held = [connection]
    server.hanging = {"fetch"}

    def fetch() -> None:
        driver.run("fetch", held.clear)

    task = connection.execute(fetch)
    del connection
    await until(server.started.is_set)
    task.cancel()
    server.release.set()
    await until(lambda: driver.closed)
    assert server.calls == ["fetch", "close"] and server.overlaps == []
