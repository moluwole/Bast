"""The `database` feature's session provider: every context's session and transaction.

`DatabaseSessions.scope(ctx, ...)` opens a session on the configured database, makes it
`ctx.session` and runs the context in one transaction (commit on a clean exit, rollback on error).
Listeners on `BastSession` watch what the session runs:

- a flush that inserts, updates or deletes, and any write statement (bulk DML, textual SQL that is
  not a read), marks the context as having written; in a read-only context such a statement is
  refused (ConfigurationError). The tenancy checks on flush (ruling R10) live in
  `bast.models.persistence`.
- with `audit_writes`, a context that wrote records one audit entry once its transaction has ended
  (ruling R11), committed ("succeeded") or rolled back ("failed" with the error's class name).

`translate_error` turns a unique, foreign-key or check violation, or a value the database
rejects, into InvalidInput; the pipeline applies it to what escapes an action (the caller's
input, but never SQLAlchemy's message, which can quote table names and values). Contexts opened
directly (`bast.context()`) let the original error escape.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Final

from sqlalchemy import TextClause, event
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import ORMExecuteState, Session, UOWTransaction

from bast._context import Context
from bast.database.engine import BastSession, get_database
from bast.errors import BastError, InvalidInput
from bast.hooks import AuditRecord, get_hooks

# Key under which a session's owning Context is kept in `session.info` (read by the flush checks).
SESSION_CONTEXT_KEY: Final = "bast_context"

# Textual SQL that starts with one of these is treated as a read; anything else counts as a write.
_READ_KEYWORDS: Final = frozenset({"SELECT", "WITH", "PRAGMA", "SHOW", "EXPLAIN", "VALUES"})


class DatabaseSessions:
    """The session provider (`bast.hooks.SessionProvider`) of the `database` feature."""

    @asynccontextmanager
    async def scope(self, ctx: Context, *, read_only: bool, audit_writes: bool) -> AsyncGenerator[None]:
        try:
            async with get_database().session() as session:
                ctx.session = session
                session.info[SESSION_CONTEXT_KEY] = ctx
                async with session.begin():
                    yield
        except BaseException as exc:
            if audit_writes and ctx.wrote:
                await _audit_exit(ctx, type(exc).__name__)
            raise
        if audit_writes and ctx.wrote:
            await _audit_exit(ctx, None)

    def translate_error(self, exc: BaseException) -> BastError | None:
        """InvalidInput for a constraint violation or a value the database rejects; else None."""
        if isinstance(exc, IntegrityError | DataError):
            return InvalidInput("The request conflicts with existing data or contains an invalid value")
        return None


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
        inputs={},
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
