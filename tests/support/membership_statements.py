"""Recording the statements the caller lookup runs, with the values bound to them: what the organization step's
membership query is (one statement object, built once) and what each request binds to it."""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from bast._context import current_context
from bast.errors import MissingContextError


@contextmanager
def caller_executions(engine: AsyncEngine) -> Generator[list[tuple[Any, dict[str, Any]]]]:
    """Each statement the doors' shared caller lookup (`caller.resolve`) executes on `engine` while open, with its
    bound values (`{}` when it was run with none)."""
    executed: list[tuple[Any, dict[str, Any]]] = []

    def on_execute(_conn: Any, clause: Any, multiparams: Any, params: Any, _options: Any) -> None:
        try:
            label = current_context().label
        except MissingContextError:
            return
        if label == "caller.resolve":
            values = multiparams[0] if multiparams else params
            executed.append((clause, dict(values or {})))

    sync_engine = engine.sync_engine
    event.listen(sync_engine, "before_execute", on_execute)
    try:
        yield executed
    finally:
        event.remove(sync_engine, "before_execute", on_execute)
