"""Request context: who is acting, for which organization, in which transaction.

The active context lives in a ContextVar, so each asyncio task (each request)
sees only its own. This isolation is what keeps organizations apart.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from sqlalchemy import TextClause, event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session, UOWTransaction

from bast.db import BastSession, get_database
from bast.errors import ConfigurationError, MissingContextError
from bast.events import dispatch

ActorType = Literal["user", "api_key", "agent", "system", "anonymous"]
Via = Literal["rest", "graphql", "tool", "internal"]


@dataclass(frozen=True)
class Actor:
    type: ActorType
    id: str | None
    roles: frozenset[str] = frozenset()

    def has_role(self, role: str) -> bool:
        """True if the actor holds `role`. The wildcard "*" counts only for system actors, so a
        user or API key that somehow holds "*" (e.g. a legacy row) gains nothing from it."""
        return role in self.roles or (self.type == "system" and "*" in self.roles)


ANONYMOUS = Actor(type="anonymous", id=None)


def system(name: str) -> Actor:
    return Actor(type="system", id=name, roles=frozenset({"*"}))


@dataclass
class Context:
    actor: Actor
    organization_id: int | None
    session: AsyncSession
    pending_events: list[tuple[str, Any]] = field(default_factory=lambda: [])
    via: Via = "internal"
    label: str = "context"
    # Framework-internal state, set by the flush and statement hooks below.
    read_only: bool = field(default=False, repr=False)
    wrote: bool = field(default=False, repr=False)
    write_refused: bool = field(default=False, repr=False)

    def emit(self, name: str, payload: Any) -> None:
        self.pending_events.append((name, payload))

    def refuse_write(self) -> ConfigurationError:
        """The error for a write attempted in a read-only context (recorded on the context)."""
        self.write_refused = True
        return ConfigurationError(
            "This context is read-only (an action declared `mutates = False`): it cannot insert, update or delete"
        )


# Key under which a session's owning Context is kept in `session.info` (read by the flush checks).
SESSION_CONTEXT_KEY = "bast_context"

_current: ContextVar[Context | None] = ContextVar("bast_context", default=None)

# Textual SQL that starts with one of these is treated as a read; anything else counts as a write.
_READ_KEYWORDS: Final = frozenset({"SELECT", "WITH", "PRAGMA", "SHOW", "EXPLAIN", "VALUES"})


def current_context() -> Context:
    ctx = _current.get()
    if ctx is None:
        raise MissingContextError()
    return ctx


def _owning_context(session: Session) -> Context | None:
    ctx = session.info.get(SESSION_CONTEXT_KEY)
    return ctx if isinstance(ctx, Context) else None


def _after_flush(session: Session, flush_context: UOWTransaction) -> None:
    """Remember that the context wrote (flushed an insert, update or delete)."""
    ctx = _owning_context(session)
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
    ctx = _owning_context(state.session)
    if ctx is None or not _is_write(state):
        return
    if ctx.read_only:
        raise ctx.refuse_write()
    ctx.wrote = True


event.listen(BastSession, "after_flush", _after_flush)
event.listen(BastSession, "do_orm_execute", _do_orm_execute)


@asynccontextmanager
async def open_context(
    *,
    actor: Actor,
    org: int | None,
    via: Via,
    label: str,
    defer_events: bool,
    read_only: bool,
    audit_writes: bool,
) -> AsyncGenerator[Context]:
    """Framework-internal: `context()` with the switches the pipeline needs.

    `read_only` refuses every write (ConfigurationError). `audit_writes` records one audit entry
    when the context wrote anything; the pipeline turns it off because it audits the action itself.
    The entry is written after the transaction has ended (ruling R11), committed or rolled back.
    """
    async with get_database().session() as session:
        ctx = Context(actor=actor, organization_id=org, session=session, via=via, label=label, read_only=read_only)
        session.info[SESSION_CONTEXT_KEY] = ctx
        token = _current.set(ctx)
        try:
            try:
                async with session.begin():
                    yield ctx
            finally:
                _current.reset(token)
        except BaseException as exc:
            if audit_writes and ctx.wrote:
                await _audit_exit(ctx, type(exc).__name__)
            raise
    if audit_writes and ctx.wrote:
        await _audit_exit(ctx, None)
    if not defer_events:
        await dispatch(ctx.pending_events)


async def _audit_exit(ctx: Context, error: str | None) -> None:
    from bast.audit import record  # bast.audit imports this module

    write = record(
        ctx_actor=ctx.actor,
        organization_id=ctx.organization_id,
        action=ctx.label,
        via=ctx.via,
        record_id=None,
        inputs={},
        outcome="succeeded" if error is None else "failed",
        error=error,
    )
    await asyncio.shield(write)  # cancelling the caller must not lose the entry


def context(
    *,
    actor: Actor,
    org: int | None,
    via: Via = "internal",
    label: str = "context",
    defer_events: bool = False,
) -> AbstractAsyncContextManager[Context]:
    """Open a session and transaction for `actor` in organization `org`; commit on clean exit, roll
    back on error. Use it outside actions (scripts, seeds, event handlers, tests):

        async with bast.context(org=1, actor=bast.system("seed"), label="seed"):
            await Customer(name="Ada", email="ada@example.com").save()

    If anything was written, one audit entry is recorded once the transaction has ended: action
    `label`, the context's actor and organization, outcome "succeeded" (committed) or "failed" with
    the error's class name (rolled back). A context that only reads records nothing.

    Events emitted inside are dispatched after the commit. With `defer_events=True` they are not:
    they stay in `ctx.pending_events` for the caller to dispatch.
    """
    return open_context(
        actor=actor, org=org, via=via, label=label, defer_events=defer_events, read_only=False, audit_writes=True
    )
