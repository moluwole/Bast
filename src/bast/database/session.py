"""The `database` feature's session provider: every context's session and transaction.

`DatabaseSessions.scope(ctx, ...)` opens a session on the configured database, makes it
`ctx.session` and runs the context in one transaction (commit on a clean exit, rollback on error);
`DatabaseSessions.commit(ctx)` commits it mid-way, and the next statement begins the next one.
Listeners on `BastSession` watch what the session runs:

- every statement sent on a context's connection (`before_cursor_execute`, whatever sent it: a flush,
  `session.execute`, the session's connection) that writes marks the context as having written; in a
  read-only context it is refused (ConfigurationError, `ctx.refuse_write()`) before it runs. Textual
  SQL is classified fail-safe (`bast.database._writes`). The tenancy checks on flush (ruling R10) live
  in `bast.models.persistence`.
- on PostgreSQL a read-only context's transaction is read-only too (`READ_ONLY_KEY`): with asyncpg,
  whose BEGIN is sent with the first statement, by its read-only flag (`BEGIN READ ONLY`, no extra
  round trip; reset when the connection next begins a transaction or goes back to the pool); else, or
  when the context joins a transaction already running, by `SET TRANSACTION READ ONLY`. The database's
  refusal (SQLSTATE 25006) is turned into the same ConfigurationError.
  These listeners are on SQLAlchemy's `Engine` and `Pool` classes: every engine in the process pays a
  dictionary lookup per statement, but only a connection a Bast session began a transaction on is
  checked, and only a flag Bast set is ever reset.
- a statement the database refuses rolls the transaction back, its earlier work included, and every later use of the
  session raises `TransactionRolledBack` (`bast.database.rolled_back`).
- with `audit_writes`, a context that wrote records one audit entry once its transaction has ended
  (ruling R11), committed ("succeeded") or rolled back ("failed" with the error's class name).

`DatabaseSessions.request()` gives a REST request one session on one connection.
The contexts that ask to join it (`join_request`: the shared caller lookup, then the
action) run on it, one after the other and in one transaction: it begins with the first statement
either runs and stays open between them, and the action commits or rolls it back where its own
transaction would end. Each is the session's owning context while it runs. With an audit hook
installed the session is pinned to one connection, checked out when the session is first used, so
the audit entry follows on it; without one nothing runs on it after that transaction, so the
transaction itself holds the connection (taken with its first statement, returned at its end) and
a request that runs no SQL checks out none. An audit entry written while the session is between
transactions (`write_session`) is committed in a transaction of its own on it, so it still comes
after the action's transaction has ended (ruling R11). Once that entry is written the pipeline
releases the session (`release_request`), before dispatching the action's events: an event
handler never holds the request's connection, nor needs a second one. A failed action's follow-ups
(`join_request="follow_up"`) run on it too, each in a transaction of its own, once the action's
transaction has been rolled back: a refusal never waits for a second connection while it holds one. Any other context, and any context while
another one owns the session (one opened inside an action's `handle`), opens its own session.

`translate_error` turns a unique, foreign-key or check violation, or a value the database
rejects, into InvalidInput; the pipeline applies it to what escapes an action (the caller's
input, but never SQLAlchemy's message, which can quote table names and values). Contexts opened
directly (`bast.context()`) let the original error escape.
"""

import asyncio
import logging
import re
import weakref
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Final, cast
from weakref import WeakKeyDictionary

from anyio import CancelScope
from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine, ExceptionContext, RootTransaction
from sqlalchemy.engine.default import DefaultExecutionContext
from sqlalchemy.exc import DBAPIError, StatementError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import Session, SessionTransaction, UOWTransaction
from sqlalchemy.pool import ConnectionPoolEntry, Pool
from sqlalchemy.sql.elements import ReleaseSavepointClause, RollbackToSavepointClause, SavepointClause

from bast._context import SESSION_CONTEXT_KEY, Context, Held, RequestJoin, finish, shielded, write_entry
from bast._dialects import MYSQL_FAMILY
from bast.database._writes import is_write_sql
from bast.database.cancel_safe import cancel_safely
from bast.database.dialect import (
    _STATEMENT_TIMEOUT_SQL,  # pyright: ignore[reportPrivateUsage]
    _bounded_statement,  # pyright: ignore[reportPrivateUsage]
    _odbc_timeout,  # pyright: ignore[reportPrivateUsage]
    _statement_timeout_sql,  # pyright: ignore[reportPrivateUsage]
)
from bast.database.engine import BastSession, get_database
from bast.database.refusal import is_refused_value, refused_input, refused_pending_change, refused_write, refusal_of
from bast.database.odbc import OdbcConnection, without_waiting
from bast.database.rolled_back import (
    GIVEN_UP,
    forget_ended,
    make_bast_transaction,
    note_refusal,
    refuse_failed,
    refuse_given_up,
    root_has_failed,
    undisturbed,
)
from bast.errors import BastError, Busy
from bast.hooks import audit_record, get_hooks

logger = logging.getLogger("bast.database")

# SESSION_CONTEXT_KEY (from bast._context): the key under which a session's owning Context is kept in
# `session.info`, read by the flush checks.

READ_ONLY_KEY: Final = "bast_read_only"
"""`session.info` key: the transactions the session begins for its owner are read-only (PostgreSQL)."""

_TRANSACTION_READ_ONLY: Final = "bast_transaction_read_only"
"""`session.info` key: the session's current transaction is read-only."""

_FLAGGED_READ_ONLY: Final = "bast_asyncpg_read_only"
"""Pool record `info` key: Bast set asyncpg's read-only flag on this connection (to be reset)."""

_SET_READ_ONLY: Final = "SET TRANSACTION READ ONLY"

_SENDING_BOUND: Final = "bast_sending_statement_timeout"
"""Connection `info` key, set only while `_bound_statements` sends its own `SET LOCAL statement_timeout`: the one
statement of that text the write check lets by (the same text from anyone else is refused in a read-only context)."""

_ODBC_TIMEOUT: Final = "bast_odbc_timeout"
"""Pool record `info` key: the driver's query timeout before Bast bounded this connection's statements (SQL
Server, `open_context(statement_timeout=...)`), put back when it next begins or goes back to the pool."""

READ_ONLY_TRANSACTION: Final = "25006"
"""PostgreSQL's SQLSTATE read_only_sql_transaction."""

_UNKNOWN: Final = object()

COMMIT_GRACE: Final[float] = 5.0
"""Seconds a cancelled call waits for the database's answer to a COMMIT already sent (`_commit`), at most. Past it
nobody knows whether the change was saved: the call is audited "unknown". `JOB_VISIBILITY_MARGIN` covers it."""

_COMMIT_SENT: Final = "bast_commit_sent"
"""`session.info` key: the COMMIT of the transaction `_commit` ends has been handed to the driver."""

_given_up: "set[asyncio.Task[None]]" = set()
"""The sessions of commits nobody waits for any more, each until its connection is closed (`_give_up`)."""


@dataclass(eq=False)
class _RequestSession:
    """A REST request's one session (`DatabaseSessions.request`), opened on first use."""

    read_only: bool = False
    """The request's action does not mutate: the caller lookup's transaction is read-only too."""
    connection: AsyncConnection | None = None
    session: AsyncSession | None = None
    finished: bool = False
    """An action has ended its transaction on it: nothing joins any more."""
    closed: bool = False
    writers: set["asyncio.Task[Any]"] = field(default_factory=lambda: set())
    """The tasks writing an audit entry on it right now (shielded tasks can outlive the request)."""
    _opening: asyncio.Lock = field(default_factory=asyncio.Lock)
    """Held while the connection is checked out or returned: two tasks using it first at once
    share one connection, and `close` never misses one still being checked out."""

    async def open(self) -> AsyncSession:
        async with self._opening:
            if self.closed:
                raise RuntimeError("the request session is closed")
            if self.session is None:
                database = get_database()
                if get_hooks().audit is None:
                    # Nothing is written on it after the action's transaction (no audit entry),
                    # so it never needs a second one: its transaction takes the connection with
                    # its first statement and returns it at its end (one checkout, no extra
                    # round into SQLAlchemy to pin one).
                    self.session = database.session()
                else:
                    # The audit entry follows the action's transaction on the same connection.
                    self.connection = await database.engine.connect()
                    self.session = database.session(bind=self.connection)
            return self.session

    def unowned(self) -> bool:
        """Open, and no context is running on it."""
        return not self.closed and (self.session is None or owning_context(self.session.sync_session) is None)

    def joinable(self) -> bool:
        return not self.finished and not self.writers and self.unowned()

    def between_transactions(self) -> bool:
        return not self.writers and self.unowned() and (self.session is None or not self.session.in_transaction())

    def releasable(self) -> bool:
        """An action has ended its transaction on it, and nothing is running on it."""
        return self.finished and not self.writers and self.unowned()

    def done(self) -> bool:
        """Closed and fully returned: no audit write left to wait for, no close still returning
        the connection (closing it again would do nothing)."""
        return (
            self.closed
            and not self.writers
            and not self._opening.locked()
            and self.session is None
            and self.connection is None
        )

    async def close(self) -> None:
        """Wait for the audit writes still running on it, then return its connection (once:
        closing it again does nothing)."""
        self.closed = True
        while self.writers:
            await asyncio.wait(set(self.writers))
        async with self._opening:
            session, connection = self.session, self.connection
            self.session = self.connection = None
            try:
                if session is not None:
                    if session.in_transaction():
                        await session.close()
                    else:
                        # No transaction (the action committed or rolled back): closing does no
                        # I/O, so it runs here, without a bridge into SQLAlchemy's greenlet.
                        session.sync_session.close()
            finally:
                if connection is not None:
                    await connection.close()


_request: ContextVar[_RequestSession | None] = ContextVar("bast_request_session", default=None)


class DatabaseSessions:
    """The session provider (`bast.hooks.SessionProvider`) of the `database` feature."""

    @asynccontextmanager
    async def request(self, *, read_only: bool = False) -> AsyncGenerator[None]:
        """One session for a REST request, shared by the contexts that join it; see `SessionProvider.request`."""
        state = _RequestSession(read_only=read_only)
        token = _request.set(state)
        held: Held | None = None
        try:
            yield
        except asyncio.CancelledError as error:
            held = Held(error)
            raise
        finally:
            _request.reset(token)
            try:
                if state.done():  # usually closed already by `release_request`: no task then
                    pass
                elif held is None:
                    await shielded(state.close(), what="Closing a request's session")
                else:  # a cancelled request still returns its connection, and waits for it only so long
                    await finish(state.close(), held, what="Closing a request's session")
            except Exception:
                if not state.finished:
                    raise
                # The action's transaction has ended: a failure to close must not replace its answer.
                logger.exception("Closing the request session failed")

    async def release_request(self) -> None:
        """Close the request's session early, once its action has finished; see `SessionProvider.release_request`."""
        state = _request.get()
        if state is None or not state.releasable():
            return
        try:
            await shielded(state.close(), what="Closing a request's session")
        except Exception:
            # The action's transaction has ended: a failure to close must not replace its answer.
            logger.exception("Closing the request session failed")

    @asynccontextmanager
    async def scope(
        self, ctx: Context, *, read_only: bool, audit_writes: bool, join_request: RequestJoin | None = None
    ) -> AsyncGenerator[None]:
        """A session and transaction for `ctx`, committed on a clean exit; see `SessionProvider.scope`."""
        joined = None if join_request is None else _request.get()
        try:
            if joined is not None and (
                joined.between_transactions() if join_request == "follow_up" else joined.joinable()
            ):
                assert join_request is not None
                async with _joined(joined, ctx, join_request):
                    yield
            else:
                session = get_database().session()
                try:
                    ctx.session = session
                    session.info[SESSION_CONTEXT_KEY] = ctx
                    session.info[READ_ONLY_KEY] = read_only  # every transaction it begins, after a `commit(ctx)` too
                    # No `session.begin()` block: it forbids `commit` inside it. The session begins
                    # on its first statement and again after each `commit(ctx)`.
                    try:
                        yield
                        await _commit(ctx, session)
                    except BaseException as exc:
                        if _is_given_up(session):
                            raise
                        await _roll_back(ctx, session, exc)
                        # A change never saved, refused as another statement wrote it first: answered as `_checked` does.
                        refused = refused_pending_change(exc) if isinstance(exc, StatementError) else None
                        if refused is None:
                            raise
                        try:
                            raise refused
                        finally:
                            refused.__context__ = None  # `exc` holds the row's values
                except BaseException:
                    if not _is_given_up(session):
                        with without_waiting(ctx.has_follow_ups):
                            await session.__aexit__(None, None, None)
                    raise
                ctx.interrupted = await finish(  # committed
                    session.close(), ctx.interrupted, what="Closing a session"
                )
        except BaseException as exc:
            if audit_writes and ctx.wrote:
                try:
                    await _audit_exit(ctx, exc)
                except Exception:
                    if isinstance(exc, Exception):
                        raise  # auditing fails closed
                    # A cancellation always propagates, as from an action (`bast.pipeline._finish_failed`).
                    logger.exception(
                        "Could not audit the cancelled context %r%s (organization %s); %s propagates",
                        ctx.label,
                        ", whose commit was not answered: its change may be saved" if ctx.commit_unknown else "",
                        ctx.organization_id,
                        type(exc).__name__,
                    )
            raise
        if audit_writes and ctx.wrote:
            await _audit_exit(ctx, None)

    async def commit(self, ctx: Context) -> Held | None:
        """Commit `ctx`'s transaction now; see `SessionProvider.commit`."""
        return await _commit(ctx, ctx.session)

    async def cancel_safely[T](self, work: Callable[[], Awaitable[T]], *, deadline: float | None = None) -> T:
        """`work()`, never cancelled inside the driver; see `SessionProvider.cancel_safely`."""
        return await cancel_safely(work, deadline=deadline)

    def translate_error(self, exc: BaseException) -> BastError | None:
        """InvalidInput for a constraint violation or a value the database rejects; Busy for a lock wait or a
        statement that timed out; else None. The result carries `refusal_of(exc)` as its `database`; the pipeline raises it
        with no `__cause__` or `__context__`, since `exc` holds the statement's bound values."""
        translated: BastError
        if is_refused_value(exc):
            # A constraint Bast names (`name_refusal`) gets its own answer, as a save's refusal does.
            return refused_input("The request conflicts with existing data or contains an invalid value", refusal_of(exc))
        elif isinstance(exc, DBAPIError) and (is_lock_timeout(exc.orig) or is_statement_timeout(exc.orig)):
            translated = Busy()
        else:
            return None
        translated.database = refusal_of(exc)  # names and codes only: `exc` itself is never chained to it
        return translated


async def end_unwritten_transaction(ctx: Context) -> bool:
    """End `ctx`'s transaction where that can lose nothing, so that its next statement begins a new one; whether it did.

    For an action that reads first and locks later: on MySQL and MariaDB every plain read of a transaction sees the
    database as its first read did, however long the action then waited for a lock. Three cases, none to simplify away:

    1. Nothing was written, and the transaction is the session's own: it is rolled back. Never committed: a commit
       would make permanent whatever Bast failed to notice, even if the action is refused later.
    2. Something was written or locked (`ctx.wrote`, or a change waiting in the session), a password rule of the app's,
       say: the transaction stays open, so that write still commits or rolls back with the action. Its plain reads then
       stay as old as they were; locking reads are current all the same.
    3. The transaction belongs to someone else, such as a test suite that binds the session to a connection inside a
       transaction of its own: it stays open. The session's rollback would roll that one back too, its rows included.
       SQLAlchemy has no public way to ask; `SessionTransaction._connections` says whether the session began it
       (pinned by tests/database/test_unwritten_transaction.py), except in `control_fully` mode, which ends an outer
       transaction as if it were its own: in that mode it always stays open.

    A write no statement shows (a `SELECT` of a function that writes), or a setting such a function makes for the
    transaction (`set_config(..., true)`), is not noticed, and case 1 undoes it. What was
    loaded is detached first: a rollback expires the session's objects, and reading one would then fail. A transaction
    a refused statement finished raises `TransactionRolledBack`, as any other use of it does."""
    session = ctx.session.sync_session
    transaction = session.get_transaction()
    if transaction is None:
        return False
    refuse_failed(session)
    if ctx.wrote or session.new or session.dirty or session.deleted:
        return False
    held: Any = cast(Any, transaction)._connections.values()
    own = all(isinstance(entry[1], RootTransaction) and entry[2] for entry in held)  # [2]: the session is to commit it
    if not own or session.join_transaction_mode == "control_fully" or session.in_nested_transaction():
        return False
    session.expunge_all()
    await ctx.session.rollback()
    return True


MYSQL_LOCK_WAIT_TIMEOUT: Final = 1205
MYSQL_LOCK_NOWAIT: Final = 3572
"""MySQL's ER_LOCK_NOWAIT: a `NOWAIT` lock (`Query.for_update(nowait=True)`) found the row locked. MariaDB gives 1205."""
POSTGRES_LOCK_NOT_AVAILABLE: Final = "55P03"
SQLSERVER_LOCK_TIMEOUT: Final = "(1222)"


POSTGRES_QUERY_CANCELED: Final = "57014"
MYSQL_QUERY_TIMEOUT: Final = 3024
MARIADB_STATEMENT_TIMEOUT: Final = 1969
ODBC_QUERY_TIMEOUT: Final = "HYT00"


def is_statement_timeout(orig: BaseException | None) -> bool:
    """Whether the driver error `orig` is a statement the database stopped at its bound (`open_context(
    statement_timeout=...)`): PostgreSQL SQLSTATE 57014 (query_canceled), MySQL 3024, MariaDB 1969, ODBC SQLSTATE
    HYT00 (SQL Server's query timeout)."""
    if orig is None:
        return False
    args = getattr(orig, "args", ())
    if args and args[0] in (MYSQL_QUERY_TIMEOUT, MARIADB_STATEMENT_TIMEOUT, ODBC_QUERY_TIMEOUT):
        return True
    return POSTGRES_QUERY_CANCELED in (getattr(orig, "pgcode", None), getattr(orig, "sqlstate", None))


def is_lock_timeout(orig: BaseException | None) -> bool:
    """Whether the driver error `orig` is a lock wait that timed out: MySQL/MariaDB 1205, PostgreSQL SQLSTATE
    55P03 (lock_not_available), SQL Server 1222, SQLite "database is locked" (its busy timeout). A `NOWAIT` lock
    that finds the row locked is one too: the same errors, and MySQL 3572."""
    if orig is None:
        return False
    args = getattr(orig, "args", ())
    if args and args[0] in (MYSQL_LOCK_WAIT_TIMEOUT, MYSQL_LOCK_NOWAIT):
        return True
    if POSTGRES_LOCK_NOT_AVAILABLE in (getattr(orig, "pgcode", None), getattr(orig, "sqlstate", None)):
        return True
    text = str(orig)
    return SQLSERVER_LOCK_TIMEOUT in text or "database is locked" in text


async def _checked(write: Callable[[], Awaitable[None]]) -> None:
    """Commit or flush with `write`. A change never given to `save()` reaches the database only here: one it refuses is
    `InvalidInput`, as from a save, with nothing chained (the error holds the row's values). Any other error is raised
    as it is: a lock wait, a lost connection."""
    try:
        await write()
        return
    except StatementError as exc:
        if not is_refused_value(exc):
            raise
        refused = refused_write("A change made in this context", exc)
    raise refused


async def _commit(ctx: Context, session: AsyncSession, state: _RequestSession | None = None) -> Held | None:
    """Commit `session`'s transaction for `ctx`. Returns the cancellation held back for it (`ctx.interrupted` too).

    Until the COMMIT is sent a cancellation stops it, and the transaction is rolled back. Once sent, only the
    database knows how it ends, so a cancellation waits for its answer, `COMMIT_GRACE` seconds at most: saved, the
    context ends cleanly; refused, the cancellation is raised; not answered, it is raised with `ctx.commit_unknown`
    set, and the session (`state`'s, in a REST request) is given up.

    It runs in a task of its own, the one way to keep a cancellation out of the driver: nothing more is sent to the
    database. A read-only context saves nothing, and a session with no transaction sends nothing: neither has one."""
    refuse_given_up(session.sync_session)  # the call caught the cancellation of an earlier commit (a chunk's)
    if ctx.read_only or not session.in_transaction():
        await _checked(session.commit)
        return None
    session.info.pop(_COMMIT_SENT, None)
    task = asyncio.ensure_future(_checked(session.commit))
    try:
        await asyncio.wait({task})
    except asyncio.CancelledError as error:
        cancelled = error
    else:
        task.result()
        return None
    held = Held(cancelled)
    end = asyncio.get_running_loop().time() + COMMIT_GRACE
    stopped = not session.info.get(_COMMIT_SENT)
    if stopped:
        await _wait_until_stopped(task, held)
    else:
        await _wait_for_answer(task, held, end)
    if not task.done():
        ctx.commit_unknown = True
        _give_up(task, session, state)
        raise held.committed().error  # its audit entry has time of its own
    if task.cancelled():  # before the COMMIT was sent, or the event loop is closing and cancelled the commit itself
        ctx.commit_unknown = bool(session.info.get(_COMMIT_SENT))
        raise held.error
    if (error := task.exception()) is not None:
        # The connection lost as it committed is no answer either.
        ctx.commit_unknown = not stopped and isinstance(error, DBAPIError) and error.connection_invalidated
        logger.warning("The commit of a cancelled call failed: %s", type(error).__name__)
        raise held.error
    ctx.interrupted = held.committed()
    return ctx.interrupted


async def _wait_for_answer(task: "asyncio.Task[None]", held: Held, end: float) -> None:
    """Wait for a commit whose call is cancelled, until `end` whatever other cancellations come."""
    loop = asyncio.get_running_loop()
    while not task.done() and (left := end - loop.time()) > 0:
        try:
            with CancelScope(shield=True):  # anyio's scope cancels again on every turn of the loop
                await asyncio.wait({task}, timeout=left)
        except asyncio.CancelledError as error:
            held.again(error)


async def _wait_until_stopped(task: "asyncio.Task[None]", held: Held) -> None:
    """Cancel a commit not sent yet, and wait for its end. Every further cancellation goes on to it, as if it ran in the
    call's own task: a rollback or a close that hangs can be cut off."""
    task.cancel()
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as error:
            held.again(error)
            task.cancel()


def _on_commit(conn: Connection) -> None:
    """The COMMIT is handed to the driver next: from here on only the database knows how it ends (`_commit`)."""
    session = _session_of(conn)
    if session is not None:
        session.info[_COMMIT_SENT] = True


async def _roll_back(ctx: Context, session: AsyncSession, error: BaseException) -> None:
    """End `ctx`'s transaction after `error`. One that has follow-ups, also from an error raised as it committed, does not
    wait for a statement that was cancelled: they need the time, and take another connection."""
    ctx.has_follow_ups = ctx.has_follow_ups or bool(getattr(error, "follow_ups", None))
    with without_waiting(ctx.has_follow_ups):
        await session.rollback()


def _is_given_up(session: AsyncSession) -> bool:
    return bool(session.info.get(GIVEN_UP))


def _give_up(task: "asyncio.Task[None]", session: AsyncSession, state: _RequestSession | None) -> None:
    """Leave a commit the database does not answer: its connection is closed, never used again, once the driver lets
    go of it. Nobody waits for that. A request goes on without them: what follows takes a connection of its own."""
    session.info[GIVEN_UP] = True
    connection = None
    if state is not None:
        connection, state.session, state.connection = state.connection, None, None
    task.cancel()

    async def close() -> None:
        await asyncio.wait({task})
        if not task.cancelled():
            task.exception()  # retrieved: the call was audited "unknown", whatever it says
        try:
            await session.close()
            if connection is not None:
                await connection.close()
        except Exception as exc:
            logger.warning("Closing the connection of an unanswered commit failed: %s", type(exc).__name__)

    closing = asyncio.ensure_future(close())
    _given_up.add(closing)
    closing.add_done_callback(_given_up.discard)


@asynccontextmanager
async def _joined(state: _RequestSession, ctx: Context, join: RequestJoin) -> AsyncGenerator[None]:
    """Run `ctx` on the request session: in its open transaction, else a new one. On error the
    transaction is rolled back. On a clean exit "continue" flushes (so a change `ctx` made is
    checked against `ctx`'s rules, as its own commit would) and leaves the transaction open;
    "finish" and "follow_up" commit it ("follow_up" starts between transactions: its transaction
    is its own). After either every object is expunged, as closing the context's own
    session would: the caller lookup's records are never handed to the action as its own (it
    loads fresh instances), and the action's records (event payloads, the result) are detached,
    so nothing left dirty in them can be flushed later by another transaction on the session."""
    session = await state.open()
    ctx.session = session
    previous = session.info.get(SESSION_CONTEXT_KEY)
    previous_read_only = session.info.get(READ_ONLY_KEY, False)
    session.info[SESSION_CONTEXT_KEY] = ctx
    # A transaction begun by the caller lookup ("continue") is read-only only when the action that
    # follows it in the same transaction is too.
    session.info[READ_ONLY_KEY] = ctx.read_only and (join != "continue" or state.read_only)
    try:
        # No explicit BEGIN: the session begins on its first statement (one bridge into
        # SQLAlchemy fewer), and a context that runs none costs no transaction at all.
        try:
            if (
                session.info[READ_ONLY_KEY]
                and session.in_transaction()
                and not session.info.get(_TRANSACTION_READ_ONLY)
                and session.get_bind().dialect.name == "postgresql"
            ):
                # Joining a transaction a writer could still have used (an MCP caller lookup's): from
                # here on it is read-only (PostgreSQL allows read-write to read-only at any point).
                await _make_read_only(session)
            yield
            if join != "continue":
                await _commit(ctx, session, state)
            else:
                await _checked(session.flush)
                session.expunge_all()
        except BaseException as exc:
            if not _is_given_up(session):
                await _roll_back(ctx, session, exc)
            raise
    finally:
        session.info[SESSION_CONTEXT_KEY] = previous
        session.info[READ_ONLY_KEY] = previous_read_only
        if join != "continue":
            if join == "finish":
                state.finished = True
            if not _is_given_up(session):
                session.expunge_all()


@asynccontextmanager
async def write_session() -> AsyncGenerator[AsyncSession]:
    """A session for one write that commits on its own (an audit entry), not in any context.

    Inside a REST request whose session is between transactions (the action's has ended, or a
    refused caller's lookup was rolled back) it is that session: the caller commits its own
    transaction on it, and an error rolls it back. Otherwise a new session, closed on exit.
    """
    state = _request.get()
    task = asyncio.current_task()
    if state is None or task is None or not state.between_transactions():
        async with get_database().session() as session:
            yield session
        return
    state.writers.add(task)  # before any await: `close` waits for it, nothing else joins meanwhile
    try:
        session = await state.open()
        try:
            yield session
        except BaseException:
            await session.rollback()
            raise
    finally:
        state.writers.discard(task)


async def _audit_exit(ctx: Context, error: BaseException | None) -> None:
    sink = get_hooks().audit
    if sink is None:
        return
    entry = audit_record(
        actor=ctx.actor,
        organization_id=ctx.organization_id,
        action=ctx.label,
        via=ctx.via,
        outcome="succeeded" if error is None else "unknown" if ctx.commit_unknown else "failed",
        error=None if error is None else type(error).__name__,
    )
    what = f"The audit entry of {ctx.label!r} (organization {ctx.organization_id})"
    if error is None:  # committed: the context's events still have to go out
        ctx.interrupted = await finish(sink.record(entry), ctx.interrupted, what=what)
    else:
        await write_entry(sink.record(entry), error, unknown=ctx.commit_unknown, what=what)


def owning_context(session: Session) -> Context | None:
    """The Context `session` was opened for, if any."""
    ctx = session.info.get(SESSION_CONTEXT_KEY)
    return ctx if isinstance(ctx, Context) else None


def _after_flush(session: Session, flush_context: UOWTransaction) -> None:
    """Remember that the context wrote (flushed an insert, update or delete)."""
    ctx = owning_context(session)
    if ctx is None:
        return
    if session.new or session.deleted or any(session.is_modified(obj) for obj in session.dirty):
        ctx.wrote = True


_sessions: "WeakKeyDictionary[Connection, weakref.ref[Session]]" = WeakKeyDictionary()
"""The session each connection is running a transaction for (`after_begin`): the owning context is read
from it when a statement runs, since a request's session changes owner between contexts. Both are held
weakly: a pinned request session is bound to the very connection it is keyed by."""


def _session_of(conn: Connection) -> Session | None:
    """The session whose transaction `conn` runs, if any."""
    ref = _sessions.get(conn)
    return None if ref is None else ref()


def _after_begin(session: Session, transaction: SessionTransaction, connection: Connection) -> None:
    """A session began a transaction on `connection`: statements on it now belong to the session; on
    PostgreSQL the transaction is read-only when the session's context is (`READ_ONLY_KEY`); and each of its
    statements is bounded when the context asks for that (`Context.statement_timeout`)."""
    if transaction.nested:
        return  # a savepoint, inside a transaction already set up
    _sessions[connection] = weakref.ref(session)
    _begin_read_only(session, connection)
    ctx = owning_context(session)
    if ctx is not None and ctx.statement_timeout is not None:
        _bound_statements(connection, ctx.statement_timeout)


def _bound_statements(connection: Connection, seconds: float) -> None:
    """Have the database stop any statement of the transaction `connection` just began past `seconds`: on
    PostgreSQL by `SET LOCAL statement_timeout` (one statement, after the read-only flag so asyncpg still sends
    `BEGIN READ ONLY`), on SQL Server by the driver's query timeout (no statement; undone in `_on_begin` and
    `_on_checkin`). MySQL and MariaDB bound each statement as it is sent (`_before_cursor_execute`); SQLite cannot.
    A PostgreSQL connection the app put in autocommit has no transaction for `SET LOCAL` to last: it is unbounded
    (Bast's own engine never does that)."""
    name = connection.dialect.name
    sql = _statement_timeout_sql(name, seconds)
    if sql is not None:
        connection.info[_SENDING_BOUND] = True
        try:
            connection.exec_driver_sql(sql)
        finally:
            connection.info.pop(_SENDING_BOUND, None)
        return
    if name == "mssql":
        driver = _odbc_connection(connection.connection.dbapi_connection)
        if driver is None:
            return
        record = connection.connection.info
        if _ODBC_TIMEOUT not in record:
            record[_ODBC_TIMEOUT] = driver.timeout
        driver.timeout = _odbc_timeout(seconds)


def _odbc_connection(dbapi_connection: Any) -> Any:
    """The pyodbc connection under SQLAlchemy's adapter (`_connection`) and aioodbc's (`_conn`), whose `timeout`
    applies to the cursors it creates from then on; None when there is none (the statements are then unbounded)."""
    candidate = dbapi_connection
    for _ in range(3):  # SQLAlchemy's adapter, aioodbc's connection, pyodbc's (behind Bast's)
        if candidate is None or isinstance(candidate, OdbcConnection) or type(candidate).__module__ == "pyodbc":
            return candidate
        candidate = getattr(candidate, "_connection", None) or getattr(candidate, "_conn", None)
    return None


def _restore_odbc_timeout(dbapi_connection: Any, info: dict[Any, Any]) -> None:
    if _ODBC_TIMEOUT not in info:
        return
    previous = info.pop(_ODBC_TIMEOUT)
    driver = _odbc_connection(dbapi_connection)
    if driver is not None:
        driver.timeout = previous


def _begin_read_only(session: Session, connection: Connection) -> None:
    """On PostgreSQL, make the transaction `connection` just began read-only when the session's context is."""
    read_only = bool(session.info.get(READ_ONLY_KEY)) and connection.dialect.name == "postgresql"
    session.info[_TRANSACTION_READ_ONLY] = read_only
    if not read_only:
        return
    dialect: Any = connection.dialect
    dbapi: Any = connection.connection.dbapi_connection
    if dialect.driver == "asyncpg" and dbapi is not None and getattr(dbapi, "_transaction", _UNKNOWN) is None:
        if getattr(dbapi, "isolation_level", None) == "autocommit":
            session.info[_TRANSACTION_READ_ONLY] = False  # no transaction at all: only the statement check
            return
        if not dialect.get_readonly(dbapi):  # else the app's own `postgresql_readonly` already does it
            # asyncpg's BEGIN is sent with the first statement: it becomes `BEGIN READ ONLY`, at no
            # extra round trip. Reset when the connection next begins or goes back to the pool.
            dialect.set_readonly(dbapi, True)
            connection.connection.info[_FLAGGED_READ_ONLY] = True
    else:
        connection.exec_driver_sql(_SET_READ_ONLY)


async def _make_read_only(session: AsyncSession) -> None:
    """Make the session's open transaction read-only from here on (PostgreSQL only)."""
    connection = await session.connection()
    if not session.info.get(_TRANSACTION_READ_ONLY):  # `connection()` may have just begun it read-only
        await connection.exec_driver_sql(_SET_READ_ONLY)
        session.info[_TRANSACTION_READ_ONLY] = True


def _on_begin(conn: Connection) -> None:
    """Every transaction starts read-write, as far as Bast is concerned, whatever the last one on its
    connection was: only a flag Bast set itself is taken off. On SQL Server, a connection that was given up is replaced
    as a session begins: SQLAlchemy may not know, when the cancelled call was the close of a cursor (`bast.database.odbc`)."""
    if conn.invalidated:
        return  # SQLAlchemy takes a new connection next, where it can fail cleanly
    record = conn.connection
    if conn.dialect.name == "mssql":
        driver = _odbc_connection(record.dbapi_connection)
        if isinstance(driver, OdbcConnection) and driver.lost:
            conn.invalidate()
            return  # SQLAlchemy takes a new one next, where it can fail cleanly: in here, later commits would do nothing
    if record.info.pop(_FLAGGED_READ_ONLY, False) and record.dbapi_connection is not None:
        dialect: Any = conn.dialect
        dialect.set_readonly(record.dbapi_connection, False)
    if _ODBC_TIMEOUT in record.info:  # and unbounded, unless its context asks again (`_after_begin`)
        _restore_odbc_timeout(record.dbapi_connection, record.info)


def _on_checkin(dbapi_connection: Any, connection_record: ConnectionPoolEntry) -> None:
    """A connection goes back to the pool read-write (asyncpg's flag would otherwise stay on it)."""
    if connection_record.info.pop(_FLAGGED_READ_ONLY, False) and dbapi_connection is not None:
        dbapi_connection.readonly = False  # what the asyncpg dialect's `set_readonly(.., False)` does
    if _ODBC_TIMEOUT in connection_record.info:  # a SQL Server connection Bast bounded (`_bound_statements`)
        _restore_odbc_timeout(dbapi_connection, connection_record.info)


def _handle_error(exception_context: ExceptionContext) -> None:
    """The database refused a statement: its transaction is rolled back before the session is used again
    (`note_refusal`).

    PostgreSQL refused a write in a read-only transaction (SQLSTATE 25006): the same refusal as
    Bast's own (ConfigurationError, recorded on the context), for a write no statement check can see
    (a function that writes, `SELECT nextval(...)`)."""
    conn = exception_context.connection
    session = None if conn is None else _session_of(conn)
    if conn is not None and session is not None:
        note_refusal(session, conn, exception_context)
    orig = exception_context.original_exception
    if READ_ONLY_TRANSACTION not in (getattr(orig, "pgcode", None), getattr(orig, "sqlstate", None)):
        return
    ctx = None if session is None else owning_context(session)
    if ctx is not None and ctx.read_only:
        raise ctx.refuse_write() from orig


_TRANSACTION_CONTROL: Final = (SavepointClause, RollbackToSavepointClause, ReleaseSavepointClause)
"""Compiled statements that are never a write: the savepoints `begin_nested` uses."""

_DIALECT_CONTROL: Final = frozenset({"IF @@TRANCOUNT = 0 BEGIN TRANSACTION"})
"""Statements a dialect itself sends around a savepoint (SQL Server's, before `SAVE TRANSACTION`)."""

_BUSY_TIMEOUT_SQL: Final = re.compile(r"PRAGMA busy_timeout = \d+")
"""Puts SQLite's lock wait back after a `nowait` lock (`bast.models.query`). Sent after a refusal too: the setting is
the pooled connection's, not the transaction's, and would otherwise stay 0 for whoever gets the connection next."""


_LONG_STATEMENT: Final = 1024
"""Statements longer than this, compiled by SQLAlchemy, are read in their compiled form. It differs
from the text sent only by expanded parameters, unless an app's own `before_cursor_execute`
listener (`retval=True`) rewrites the text: app code, trusted as the app's own SQL is."""


def _controls_a_savepoint(statement: str, context: DefaultExecutionContext | None) -> bool:
    """Whether `statement` is SQLAlchemy's to set, release or roll back to a savepoint."""
    compiled = None if context is None else context.compiled
    return statement in _DIALECT_CONTROL or (
        compiled is not None and isinstance(compiled.statement, _TRANSACTION_CONTROL)
    )


def _before_savepoint(conn: Connection, name: str) -> None:
    """Begin the transaction SQLite's driver has not begun yet (it waits for the first write). A savepoint outside a
    transaction opens one that the savepoint's end commits, so nothing could undo it with its context."""
    if conn.dialect.name == "sqlite" and _session_of(conn) is not None:
        driver: Any = conn.connection.driver_connection
        if not driver.in_transaction:
            conn.exec_driver_sql("BEGIN")


def _statement_writes(statement: str, context: DefaultExecutionContext | None, dialect: str) -> bool:
    if context is not None:
        if context.isinsert or context.isupdate or context.isdelete or context.isddl:
            return True
        compiled = context.compiled
        if compiled is not None:
            if len(statement) > _LONG_STATEMENT and compiled.string:
                # An `IN` expanded at execution: a new long text per list size, never cached. Its
                # compiled form (`POSTCOMPILE` placeholders) is one per shape and says the same.
                statement = compiled.string
    return is_write_sql(statement, dialect)


def _before_cursor_execute(
    conn: Connection,
    cursor: Any,
    statement: str,
    parameters: Any,
    context: DefaultExecutionContext | None,
    executemany: bool,
) -> tuple[str, Any]:
    """Every statement sent on a context's connection, whatever sent it (the ORM, `session.execute`,
    the session's connection): refused once the database has refused one (`refuse_failed`); a write is
    refused in a read-only context, else noted (`ctx.wrote`). On MySQL
    and MariaDB a SELECT of a context that bounds its statements is sent bounded (`_bounded_statement`)."""
    session = _session_of(conn)
    if session is None:
        return statement, parameters
    control = _controls_a_savepoint(statement, context)
    if not undisturbed(session) and (
        root_has_failed(session) or not (control or _BUSY_TIMEOUT_SQL.fullmatch(statement))
    ):
        refuse_failed(session, conn)
    ctx = owning_context(session)
    if ctx is None or statement == _SET_READ_ONLY or (
        conn.info.get(_SENDING_BOUND) and _STATEMENT_TIMEOUT_SQL.fullmatch(statement) is not None
    ):
        return statement, parameters  # Bast's own: they only make the transaction safer
    if not control and _statement_writes(statement, context, conn.dialect.name):
        if ctx.read_only:
            raise ctx.refuse_write()
        ctx.wrote = True
    if ctx.statement_timeout is not None and conn.dialect.name in MYSQL_FAMILY:
        dialect: Any = conn.dialect
        statement = _bounded_statement(statement, bool(dialect.is_mariadb), ctx.statement_timeout)
    return statement, parameters


event.listen(BastSession, "after_flush", _after_flush)
event.listen(BastSession, "after_begin", _after_begin)
event.listen(BastSession, "before_commit", refuse_failed)
event.listen(BastSession, "after_transaction_create", make_bast_transaction)
event.listen(BastSession, "after_transaction_end", forget_ended)
event.listen(Engine, "before_cursor_execute", _before_cursor_execute, retval=True)
event.listen(Engine, "begin", _on_begin)
event.listen(Engine, "commit", _on_commit)
event.listen(Engine, "savepoint", _before_savepoint)
event.listen(Engine, "handle_error", _handle_error)
event.listen(Pool, "checkin", _on_checkin)
