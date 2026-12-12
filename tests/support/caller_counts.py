"""Counting what resolving the caller (ruling R1), and a whole request, costs the database.

A "caller" checkout, transaction or statement is one that happens while the active context is a
caller lookup (label `caller.resolve`, `auth.resolve`, `organizations.resolve` or `mcp.resolve`), or a stored
actor's lookup (`jobs.resolve_actor`, see `bast.actors`). Everything the
action's own context (and the audit entry after it) does is not counted.

`count_request_queries` counts everything on the engine instead: every checkout, BEGIN and
statement, whichever context (or none) issued it.
"""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from bast._context import Context, current_context
from bast.database.dialect import _STATEMENT_TIMEOUT_PREFIX  # pyright: ignore[reportPrivateUsage]
from bast.errors import MissingContextError

CALLER_LABELS: Final = frozenset({"caller.resolve", "auth.resolve", "organizations.resolve", "mcp.resolve", "jobs.resolve_actor"})


@dataclass
class CallerCounts:
    caller_checkouts: int = 0
    caller_transactions: int = 0
    caller_statements: int = 0
    lookups: list[str] = field(default_factory=lambda: [])
    """The label of each distinct caller lookup context that touched the database, in order."""
    _seen: list[Context] = field(default_factory=lambda: [], repr=False)
    """The contexts themselves, held: an `id()` alone can be reused once the first lookup's context is
    collected, and a second lookup would then go uncounted."""

    def _note(self, ctx: Context) -> None:
        if not any(seen is ctx for seen in self._seen):
            self._seen.append(ctx)
            self.lookups.append(ctx.label)


def _caller_lookup() -> Context | None:
    try:
        ctx = current_context()
    except MissingContextError:
        return None
    return ctx if ctx.label in CALLER_LABELS else None


@contextmanager
def count_caller_queries(engine: AsyncEngine) -> Generator[CallerCounts]:
    """Count the caller lookups' checkouts, transactions and statements on `engine` while open."""
    counts = CallerCounts()
    sync_engine = engine.sync_engine
    pool = sync_engine.pool

    def on_checkout(*_: Any) -> None:
        ctx = _caller_lookup()
        if ctx is not None:
            counts.caller_checkouts += 1
            counts._note(ctx)  # pyright: ignore[reportPrivateUsage]

    def on_begin(*_: Any) -> None:
        if _caller_lookup() is not None:
            counts.caller_transactions += 1

    def on_statement(*_: Any) -> None:
        ctx = _caller_lookup()
        if ctx is not None:
            counts.caller_statements += 1
            counts._note(ctx)  # pyright: ignore[reportPrivateUsage]

    event.listen(pool, "checkout", on_checkout)
    event.listen(sync_engine, "begin", on_begin)
    event.listen(sync_engine, "before_cursor_execute", on_statement)
    try:
        yield counts
    finally:
        event.remove(pool, "checkout", on_checkout)
        event.remove(sync_engine, "begin", on_begin)
        event.remove(sync_engine, "before_cursor_execute", on_statement)


@dataclass
class RequestCounts:
    """Everything a request costs the database, whichever context did it."""

    checkouts: int = 0
    transactions: int = 0
    """BEGINs (the engine's `begin` event): one per transaction started on a connection."""
    statements: int = 0
    by_label: dict[str, int] = field(default_factory=lambda: {})
    """Statements per label of the active context (`"-"` when none is active)."""


@contextmanager
def count_request_queries(engine: AsyncEngine) -> Generator[RequestCounts]:
    """Count every checkout, transaction (BEGIN) and statement on `engine` while open (but the `SET LOCAL
    statement_timeout` that bounds a subscription delivery context's statements on PostgreSQL)."""
    counts = RequestCounts()
    sync_engine = engine.sync_engine
    pool = sync_engine.pool

    def on_checkout(*_: Any) -> None:
        counts.checkouts += 1

    def on_begin(*_: Any) -> None:
        counts.transactions += 1

    def on_statement(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        if statement.startswith(_STATEMENT_TIMEOUT_PREFIX):
            return  # Bast's own bound on a subscription context's statements (PostgreSQL), not a query of it
        counts.statements += 1
        try:
            label = current_context().label
        except MissingContextError:
            label = "-"
        counts.by_label[label] = counts.by_label.get(label, 0) + 1

    event.listen(pool, "checkout", on_checkout)
    event.listen(sync_engine, "begin", on_begin)
    event.listen(sync_engine, "before_cursor_execute", on_statement)
    try:
        yield counts
    finally:
        event.remove(pool, "checkout", on_checkout)
        event.remove(sync_engine, "begin", on_begin)
        event.remove(sync_engine, "before_cursor_execute", on_statement)
