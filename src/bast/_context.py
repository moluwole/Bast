"""Request context: who is acting, for which organization, in which transaction.

The active context lives in a ContextVar, so each asyncio task (each request)
sees only its own. This isolation is what keeps organizations apart.
"""

from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from bast.errors import ConfigurationError, MissingContextError
from bast.events import dispatch

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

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
    pending_events: list[tuple[str, Any]] = field(default_factory=lambda: [])
    via: Via = "internal"
    label: str = "context"
    features: frozenset[str] = frozenset()
    """The features (modules) the running app has on."""
    # Framework-internal state, set by the session provider (see `bast.hooks.SessionProvider`).
    read_only: bool = field(default=False, repr=False)
    wrote: bool = field(default=False, repr=False)
    write_refused: bool = field(default=False, repr=False)
    _session: "AsyncSession | None" = field(default=None, repr=False)

    @property
    def session(self) -> "AsyncSession":
        """The context's database session; ConfigurationError when the app has no database."""
        if self._session is None:
            raise ConfigurationError("this needs the 'database' feature")
        return self._session

    @session.setter
    def session(self, value: "AsyncSession | None") -> None:
        self._session = value

    def emit(self, name: str, payload: Any) -> None:
        self.pending_events.append((name, payload))

    def refuse_write(self) -> ConfigurationError:
        """The error for a write attempted in a read-only context (recorded on the context)."""
        self.write_refused = True
        return ConfigurationError(
            "This context is read-only (an action declared `mutates = False`): it cannot insert, update or delete"
        )


_current: ContextVar[Context | None] = ContextVar("bast_context", default=None)


def current_context() -> Context:
    ctx = _current.get()
    if ctx is None:
        raise MissingContextError()
    return ctx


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

    With a session provider installed (the `database` feature) the context gets a session and
    transaction from it. `read_only` refuses every write (ConfigurationError). `audit_writes`
    records one audit entry when the context wrote anything; the pipeline turns it off because it
    audits the action itself. The entry is written after the transaction has ended (ruling R11),
    committed or rolled back. Without a session provider the context has no session. Without the
    `organizations` feature `org` must be None (else ConfigurationError): a context's
    `organization_id` is always None then.
    """
    from bast.hooks import get_hooks  # bast.hooks imports this module

    hooks = get_hooks()
    if org is not None and "organizations" not in hooks.features:
        raise ConfigurationError(
            f"organizations are not enabled in this app: a context cannot act in organization {org} "
            "(add 'organizations' to features in config/app.py, or pass org=None)"
        )
    ctx = Context(actor=actor, organization_id=org, via=via, label=label, features=hooks.features, read_only=read_only)
    token = _current.set(ctx)
    try:
        if hooks.session is None:
            yield ctx
        else:
            async with hooks.session.scope(ctx, read_only=read_only, audit_writes=audit_writes):
                yield ctx
    finally:
        _current.reset(token)
    if not defer_events:
        await dispatch(ctx.pending_events)


def context(
    *,
    actor: Actor,
    org: int | None,
    via: Via = "internal",
    label: str = "context",
    defer_events: bool = False,
) -> AbstractAsyncContextManager[Context]:
    """Open a context for `actor` in organization `org`: with the `database` feature, a session and
    transaction that commits on clean exit and rolls back on error. Use it outside actions (scripts, seeds, event handlers, tests):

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
