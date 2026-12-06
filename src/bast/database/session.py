"""The `database` feature's session provider: every context's session and transaction.

`DatabaseSessions.scope(ctx, ...)` opens a session on the configured database, makes it
`ctx.session` and runs the context in one transaction (commit on a clean exit, rollback on error);
`DatabaseSessions.commit(ctx)` commits it mid-way, and the next statement begins the next one.
Listeners on `BastSession` watch what the session runs:

- a flush that inserts, updates or deletes, and any write statement (bulk DML, textual SQL that is
  not a read), marks the context as having written; in a read-only context such a statement is
  refused (ConfigurationError). The tenancy checks on flush (ruling R10) live in
  `bast.models.persistence`.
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
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import TextClause, event
from sqlalchemy.exc import DataError, DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session, UOWTransaction

from bast._context import Context, RequestJoin
from bast._redaction import audit_inputs
from bast.database.engine import BastSession, get_database
from bast.errors import BastError, Busy, InvalidInput
from bast.hooks import AuditRecord, get_hooks

logger = logging.getLogger("bast.database")

# Key under which a session's owning Context is kept in `session.info` (read by the flush checks).
SESSION_CONTEXT_KEY: Final = "bast_context"

# Textual SQL that starts with one of these is treated as a read; anything else counts as a write.
_READ_KEYWORDS: Final = frozenset({"SELECT", "WITH", "PRAGMA", "SHOW", "EXPLAIN", "VALUES"})


@dataclass(eq=False)
class _RequestSession:
    """A REST request's one session (`DatabaseSessions.request`), opened on first use."""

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
    async def request(self) -> AsyncGenerator[None]:
        """One session for a REST request, shared by the contexts that join it; see `SessionProvider.request`."""
        state = _RequestSession()
        token = _request.set(state)
        try:
            yield
        finally:
            _request.reset(token)
            try:
                if not state.done():  # usually closed already by `release_request`: no task then
                    await asyncio.shield(state.close())  # a cancelled request still returns its connection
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
            await asyncio.shield(state.close())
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
                async with get_database().session() as session:
                    ctx.session = session
                    session.info[SESSION_CONTEXT_KEY] = ctx
                    # No `session.begin()` block: it forbids `commit` inside it. The session begins
                    # on its first statement and again after each `commit(ctx)`.
                    try:
                        yield
                        await session.commit()
                    except BaseException:
                        await session.rollback()
                        raise
        except BaseException as exc:
            if audit_writes and ctx.wrote:
                await _audit_exit(ctx, type(exc).__name__)
            raise
        if audit_writes and ctx.wrote:
            await _audit_exit(ctx, None)

    async def commit(self, ctx: Context) -> None:
        """Commit `ctx`'s transaction now; see `SessionProvider.commit`."""
        await ctx.session.commit()

    def translate_error(self, exc: BaseException) -> BastError | None:
        """InvalidInput for a constraint violation or a value the database rejects; Busy for a lock wait that
        timed out; else None."""
        if isinstance(exc, IntegrityError | DataError):
            return InvalidInput("The request conflicts with existing data or contains an invalid value")
        if isinstance(exc, DBAPIError) and is_lock_timeout(exc.orig):
            return Busy()
        return None


MYSQL_LOCK_WAIT_TIMEOUT: Final = 1205
POSTGRES_LOCK_NOT_AVAILABLE: Final = "55P03"
SQLSERVER_LOCK_TIMEOUT: Final = "(1222)"


def is_lock_timeout(orig: BaseException | None) -> bool:
    """Whether the driver error `orig` is a lock wait that timed out: MySQL/MariaDB 1205, PostgreSQL SQLSTATE
    55P03 (lock_not_available), SQL Server 1222, SQLite "database is locked" (its busy timeout)."""
    if orig is None:
        return False
    args = getattr(orig, "args", ())
    if args and args[0] == MYSQL_LOCK_WAIT_TIMEOUT:
        return True
    if POSTGRES_LOCK_NOT_AVAILABLE in (getattr(orig, "pgcode", None), getattr(orig, "sqlstate", None)):
        return True
    text = str(orig)
    return SQLSERVER_LOCK_TIMEOUT in text or "database is locked" in text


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
    session.info[SESSION_CONTEXT_KEY] = ctx
    try:
        # No explicit BEGIN: the session begins on its first statement (one bridge into
        # SQLAlchemy fewer), and a context that runs none costs no transaction at all.
        try:
            yield
            if join != "continue":
                await session.commit()
            else:
                await session.flush()
                session.expunge_all()
        except BaseException:
            await session.rollback()
            raise
    finally:
        session.info[SESSION_CONTEXT_KEY] = previous
        if join != "continue":
            if join == "finish":
                state.finished = True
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


async def _audit_exit(ctx: Context, error: str | None) -> None:
    sink = get_hooks().audit
    if sink is None:
        return
    entry = AuditRecord(
        actor=ctx.actor,
        organization_id=ctx.organization_id,
        action=ctx.label,
        via=ctx.via,
        record_id=None,
        inputs=audit_inputs({}),
        outcome="succeeded" if error is None else "failed",
        error=error,
    )
    await asyncio.shield(sink.record(entry))  # cancelling the caller must not lose the entry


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


def _is_write(state: ORMExecuteState) -> bool:
    if state.is_insert or state.is_update or state.is_delete:
        return True
    statement = state.statement
    if isinstance(statement, TextClause):
        words = statement.text.split(None, 1)
        return not words or words[0].upper() not in _READ_KEYWORDS
    return False


def _do_orm_execute(state: ORMExecuteState) -> None:
    """Statements run on the context's session (bulk DML, raw SQL): refused when read-only, else noted."""
    ctx = owning_context(state.session)
    if ctx is None or not _is_write(state):
        return
    if ctx.read_only:
        raise ctx.refuse_write()
    ctx.wrote = True


event.listen(BastSession, "after_flush", _after_flush)
event.listen(BastSession, "do_orm_execute", _do_orm_execute)
