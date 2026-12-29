"""The threads SQL Server's driver runs on, one for each open connection.

pyodbc blocks, so aioodbc runs each of its calls on a thread. Here every connection has a thread of its own, so its calls
run one after the other, and a statement that nobody waits for any more is asked to stop.
"""

import asyncio
import contextlib
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Generator
from concurrent.futures import Executor, Future
from contextvars import ContextVar
from functools import partial
from typing import Any, Final

from sqlalchemy.exc import TimeoutError as PoolTimeout

logger = logging.getLogger("bast.database")

STOP_GRACE: Final = 5.0
"""Seconds a cancelled call waits, in all, for its statement to stop and its connection to close. After that both go on
in the background, and the connection is never used again."""

_ASK_AGAIN: Final = 0.05
"""Seconds before the server is asked again to stop a statement (doubled each time, up to a second): a request that
arrives before the statement has reached the server does nothing."""
_LONGEST_PAUSE: Final = 1.0

_NOT_STATEMENTS: Final = frozenset({"close", "commit", "rollback", "cancel"})
_IN_MEMORY: Final = frozenset({"add_output_converter", "clear_output_converters"})
"""Calls that never reach the server. SQLAlchemy does not wait for them, and may go on to a setting at once."""
_CLEAN_UP: Final = frozenset({"close", "rollback"})


_waits: ContextVar[bool] = ContextVar("bast_odbc_waits", default=True)


def waits() -> bool:
    """Whether a call sent now waits for a cancelled statement of its connection to stop (`without_waiting`)."""
    return _waits.get()


@contextlib.contextmanager
def without_waiting(when: bool = True) -> Generator[None]:
    """In this block (when `when`), a clean-up does not wait for a cancelled statement, nor go on waiting once it is
    cancelled itself: the connection is closed in the background at once, and never used again. For a call that has
    follow-ups: they have little time, and take another connection."""
    token = _waits.set(_waits.get() and not when)
    try:
        yield
    finally:
        _waits.reset(token)


class OdbcThreads:
    """The threads of one engine: at most `limit` (None: no limit), so at most `limit` connections. One whose statement never ends keeps
    its thread, and a new connection waits up to `wait` seconds for a free one."""

    def __init__(self, limit: int | None, wait: float) -> None:
        self.limit = limit
        self.wait = wait
        self._lock = threading.RLock()  # re-entrant: Python may collect a connection, and so close it, at any point
        self._open: set[_Calls] = set()
        self._waiting: deque[tuple[Future[None], _Calls]] = deque()

    async def connect(self, **options: Any) -> Any:
        """A new aioodbc connection (SQLAlchemy's `async_creator_fn`), on a thread of its own."""
        import aioodbc  # pyright: ignore[reportMissingImports]

        calls = await self._reserve()
        try:
            return await aioodbc.connect(executor=calls, **options)  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
        except BaseException:
            calls.close_later()  # refused, or cancelled: once it is made, nobody has it
            raise

    async def _reserve(self) -> "_Calls":
        loop = asyncio.get_running_loop()
        calls = _Calls(self, loop)
        with self._lock:
            if self.limit is None or len(self._open) < self.limit:
                self._open.add(calls)
                return calls
            turn: Future[None] = Future()
            place = turn, calls
            self._waiting.append(place)
        try:
            async with asyncio.timeout(self.wait):
                await asyncio.wrap_future(turn)
        except BaseException as error:
            with self._lock:
                with contextlib.suppress(ValueError):
                    self._waiting.remove(place)
                self.ended(calls)  # given a thread at the very moment it stopped waiting
                hung = sum(calls.overdue for calls in self._open)
            if not isinstance(error, TimeoutError):
                raise
            raise PoolTimeout(
                f"No thread for a new SQL Server connection within {self.wait:g} seconds: {hung} of its {self.limit} "
                "threads are held by statements that the server does not stop"
            ) from None
        return calls

    def ended(self, calls: "_Calls") -> None:
        """The connection of `calls` is closed: its place goes to the next that waits."""
        with self._lock:
            if calls in self._open:
                self._open.discard(calls)
                self._next()

    def _next(self) -> None:
        while self._waiting:
            turn, calls = self._waiting.popleft()
            if turn.set_running_or_notify_cancel():
                self._open.add(calls)
                turn.set_result(None)
                return

    def shutdown(self) -> None:
        """End every thread that has nothing to run. A connection still open gets a new one with its next call."""
        with self._lock:
            open_now = list(self._open)
        for calls in open_now:
            calls.leave()


class _Call(Future[Any]):
    """One driver call, and what may be done to it when nobody waits for it any more."""

    def __init__(self, calls: "_Calls", work: Callable[[], Any]) -> None:
        super().__init__()
        self.calls = calls
        self.work = work
        function = work.func if isinstance(work, partial) else work
        name, owner = getattr(function, "__name__", ""), getattr(function, "__self__", None)
        self.cleans_up = name in _CLEAN_UP
        self.closes = name == "close" and isinstance(owner, OdbcConnection)
        self.in_memory = name in _IN_MEMORY
        self.cursor = owner if name not in _NOT_STATEMENTS and hasattr(owner, "cancel") else None
        """The cursor whose statement this is; None for a call that must not be stopped."""
        self.waits = waits()
        """Its connection waits for a cancelled statement to stop (`without_waiting`)."""
        self.answered = False
        """Its waiter was let go before it ran, or while it did."""
        self.over: threading.Event | None = None

    def cancel(self) -> bool:
        """Called on the event loop when the task that waits is cancelled. A clean-up still runs: dropped, it would leave
        the transaction's locks in place."""
        dropped = not self.cleans_up and super().cancel()
        self.calls.unwanted(self)
        return dropped

    def answer(self, result: Any, error: BaseException | None = None) -> None:
        with contextlib.suppress(Exception):  # answered already (InvalidStateError)
            if error is None:
                self.set_result(result)
            else:
                self.set_exception(error)


class _Calls(Executor):
    """The calls of one connection, run one after the other on its thread: aioodbc's `executor` for it."""

    def __init__(self, threads: OdbcThreads, loop: asyncio.AbstractEventLoop) -> None:
        self.driver: Any = None
        """pyodbc's connection, once made."""
        self.closed = False
        self.closing = False
        """Its close was asked for."""
        self.lost = False
        """Nobody waits for it any more: only its close is still to run."""
        self.given_up = False
        """Closed by Bast, not by who uses it, who must be told."""
        self.overdue = False
        """The server did not stop a statement in time."""
        self._threads = threads
        self._loop = loop
        self._state = threading.Condition(threading.RLock())
        self._waiting: deque[_Call] = deque()
        """The calls not yet ended; the first one is running."""
        self._running: _Call | None = None
        self._stopping = threading.Lock()
        """Held while the server is asked to stop a statement, and while a statement is marked as ended: so a request can
        never reach the connection's next statement. The event loop never takes it."""
        self._thread: threading.Thread | None = None
        self._leaving = False
        self._limit: object | None = None
        """Stands for the limit of the cancelled call that what runs now, or waits, follows from."""
        self._kept: list[Any] = []
        """Cursors kept until the connection is closed: freeing one is a driver call too, and must happen on its thread."""

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        call = _Call(self, partial(fn, *args, **kwargs) if args or kwargs else fn)
        with self._state:
            if self._limit is not None and self._waiting and not call.waits:
                self._leave_behind()
            if call.closes:
                self.given_up = False
            if self.lost and (not call.closes or self.closing):
                self._kept.append(call.work)
                self._let_go(call)
                return call
            if self._limit is not None and not self._waiting and not call.cleans_up:
                self._limit = None  # the cancelled statement has ended, and the connection is used again
            if call.in_memory and not self._waiting:  # here and now: nothing else runs, nor starts under this lock
                try:
                    call.answer(call.work())
                except Exception as error:
                    call.answer(None, error)
                return call
            if call.closes:
                self.closing = True
            self._waiting.append(call)
            if self._thread is None:
                self._leaving = self.closed  # a late call of a closed connection: its thread ends right after
                # A daemon: a statement the server never ends must not keep the process from ending.
                thread = threading.Thread(target=self._work, name="bast-odbc", daemon=True)
                try:
                    thread.start()
                except RuntimeError as error:  # the machine is at its limit, or the process is ending
                    self._waiting.pop()
                    if not call.closes:
                        raise
                    self._close_here(call, error)
                    return call
                self._thread = thread
            else:
                self._state.notify()
        return call

    def _close_here(self, call: _Call, error: RuntimeError) -> None:
        """No thread to close it on, and none that uses it: close it now, so that its place is free again."""
        logger.debug("No thread to close a SQL Server connection on: %s", error)
        try:
            self.close()
        except Exception as failure:
            call.answer(None, failure)
        else:
            call.answer(None)

    def close_later(self) -> None:
        """Close the connection on its thread, after what runs there, with nobody waiting."""
        if not self.closing:
            self.submit(OdbcConnection(self).close)

    def leave(self) -> None:
        with self._state:
            self._leaving = True
            self._state.notify()

    def on_its_thread(self) -> bool:
        return threading.current_thread() is self._thread

    def refuse_while_running(self) -> None:
        """For what SQLAlchemy and Bast do straight on the connection, on the event loop's thread."""
        with self._state:
            busy = bool(self._waiting)
        if busy and not self.on_its_thread():
            import pyodbc  # pyright: ignore[reportMissingImports]

            raise pyodbc.ProgrammingError("HY010", "A statement of this connection is still running")  # pyright: ignore

    def _work(self) -> None:
        while True:
            with self._state:
                while not self._waiting:
                    if self._leaving:
                        self._thread = None
                        return
                    self._state.wait()
                call = self._waiting[0]
                wanted = call.cleans_up if call.answered else call.set_running_or_notify_cancel()
                if wanted:
                    self._running = call
                    if not call.cleans_up:
                        self._limit = None  # the cancelled call has ended: this one has a time of its own
            outcome = self._run(call) if wanted else None
            with self._state:
                self._waiting.popleft()
            if outcome is not None:  # after it has ended: its waiter may use the connection at once
                call.answer(*outcome)
            del call, outcome  # what nobody waits for is freed here, on the connection's own thread

    def _run(self, call: _Call) -> tuple[Any, BaseException | None]:
        result, failure = None, None
        try:
            result = call.work()
            if self.driver is None and not call.closes:  # the first call made the connection
                self.driver, result = result, OdbcConnection(self)
        except BaseException as error:
            failure = error
        with self._stopping:
            self._running = None
        if call.over is not None:
            call.over.set()
        return result, failure

    def close(self) -> None:
        """On its thread only: close the driver's connection."""
        driver, self.driver = self.driver, None
        try:
            if driver is not None:
                driver.close()
        finally:
            del driver
            self._kept.clear()
            self.closed = self._leaving = True
            self._threads.ended(self)

    def unwanted(self, call: _Call) -> None:
        """On the event loop: nobody waits for `call` any more. Its statement is asked to stop, and what follows on the
        connection waits for it until one limit."""
        with self._state:
            if call not in self._waiting:
                return
            if self._limit is None and not self.overdue:
                self._limit = object()
                self._loop.call_later(STOP_GRACE, self._give_up, self._limit)
            if not call.waits:
                self._leave_behind()
            if self._running is not call or call.cursor is None or call.over is not None:
                return
            call.over = threading.Event()
            self._kept.append(call.cursor)
        self._ask_to_stop(call, call.cursor, call.over)

    def _ask_to_stop(self, call: _Call, cursor: Any, over: threading.Event) -> None:
        """Not on the event loop: the driver may block here too."""
        thread = threading.Thread(target=self._stop, args=(call, cursor, over), name="bast-odbc-stop", daemon=True)
        try:
            thread.start()
        except RuntimeError:  # the machine is at its limit: try again, as long as somebody waits
            if not over.is_set() and not self.overdue:
                self._loop.call_later(_ASK_AGAIN, self._ask_to_stop, call, cursor, over)

    def _stop(self, call: _Call, cursor: Any, over: threading.Event) -> None:
        pause, end = _ASK_AGAIN, time.monotonic() + STOP_GRACE
        while time.monotonic() < end:
            with self._stopping:
                if self._running is not call:
                    return
                try:
                    cursor.cancel()
                except Exception:
                    logger.debug("Asking SQL Server to stop a statement failed", exc_info=True)
            if over.wait(pause):
                return
            pause = min(pause * 2, _LONGEST_PAUSE)

    def _give_up(self, limit: object) -> None:
        with self._state:
            if self._limit is not limit:
                return  # what it was for has ended
            self._limit = None
            if not self._waiting:
                return
            self.overdue = True
            self._leave_behind()
        logger.warning(
            "SQL Server did not stop a cancelled call within %g seconds. Its connection is closed in the background "
            "and not used again; until then the statement may hold its locks",
            STOP_GRACE,
        )

    def _leave_behind(self) -> None:
        """Let every waiter go now, and close the connection after what still runs on it."""
        if self.lost:
            return
        self.lost = True
        if not self.closing:
            self.close_later()
            self.given_up = True
        for call in self._waiting:
            self._let_go(call)

    def _let_go(self, call: _Call) -> None:
        call.answered = True
        if call.cleans_up:
            call.answer(None)
            return
        call.answer(None, _gone())


def _gone() -> Exception:
    """08S01 (communication link failure): SQLAlchemy then takes the connection for lost."""
    import pyodbc  # pyright: ignore[reportMissingImports]

    return pyodbc.OperationalError("08S01", "The connection was given up: a cancelled statement did not stop")  # pyright: ignore


class OdbcConnection:
    """pyodbc's connection as aioodbc and SQLAlchemy see it. aioodbc closes it on the spot when Python collects it, and
    SQLAlchemy sets `autocommit` on it directly: neither may happen while a statement runs."""

    __slots__ = ("_calls",)

    _calls: _Calls

    def __init__(self, calls: _Calls) -> None:
        object.__setattr__(self, "_calls", calls)

    def __bool__(self) -> bool:
        """False once it is being closed: how aioodbc asks whether it is still open. True for one that Bast gave up, until
        its user closes it: SQLAlchemy skips the commit of a closed connection without a word."""
        return not self._calls.closing or self._calls.given_up

    @property
    def lost(self) -> bool:
        """Given up: whatever is asked of it fails, but for a rollback, as its transaction ends with it."""
        return self._calls.lost

    def close(self) -> None:
        if self._calls.on_its_thread():
            self._calls.close()
        else:
            self._calls.close_later()

    def rollback(self) -> None:
        """A method of its own, so that a connection that was given up has it too: there it is answered without a run."""
        self._calls.driver.rollback()

    def __getattr__(self, name: str) -> Any:
        driver = self._calls.driver
        if driver is None and self.lost:
            raise _gone()
        return getattr(driver, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if self.lost:
            return  # nobody uses it again, and the pool must be able to take it back
        self._calls.refuse_while_running()
        setattr(self._calls.driver, name, value)
