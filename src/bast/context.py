"""Request context: who is acting, for which organization, in which transaction.

The active context lives in a ContextVar, so each asyncio task (each request)
sees only its own. This isolation is what keeps organizations apart.
"""

from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from bast.db import get_database
from bast.errors import MissingContextError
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

    def emit(self, name: str, payload: Any) -> None:
        self.pending_events.append((name, payload))


# Key under which a session's owning Context is kept in `session.info` (read by the flush checks).
SESSION_CONTEXT_KEY = "bast_context"

_current: ContextVar[Context | None] = ContextVar("bast_context", default=None)


def current_context() -> Context:
    ctx = _current.get()
    if ctx is None:
        raise MissingContextError()
    return ctx


@asynccontextmanager
async def _context(actor: Actor, org: int | None, via: Via, defer_events: bool) -> AsyncGenerator[Context]:
    async with get_database().session() as session:
        ctx = Context(actor=actor, organization_id=org, session=session, via=via)
        session.info[SESSION_CONTEXT_KEY] = ctx
        token = _current.set(ctx)
        try:
            async with session.begin():
                yield ctx
        finally:
            _current.reset(token)
    if not defer_events:
        await dispatch(ctx.pending_events)


def context(
    *, actor: Actor, org: int | None, via: Via = "internal", defer_events: bool = False
) -> AbstractAsyncContextManager[Context]:
    """Open a session and transaction; commit on clean exit, roll back on error.

    Events emitted inside are dispatched after the commit. With `defer_events=True` they are not:
    they stay in `ctx.pending_events` for the caller to dispatch (the pipeline audits first).
    """
    return _context(actor, org, via, defer_events)
