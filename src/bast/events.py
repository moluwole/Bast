"""In-process domain events, delivered after the emitting transaction commits."""

import inspect
import logging
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from typing import Any

from bast.errors import ConfigurationError

logger = logging.getLogger("bast.events")

Handler = Callable[[Any], Awaitable[None]]

_handlers: dict[str, list[Handler]] = {}


@contextmanager
def _registry_snapshot() -> Generator[None]:
    """Restore the handler registry on exit (test isolation)."""
    saved = {name: list(fns) for name, fns in _handlers.items()}
    try:
        yield
    finally:
        _handlers.clear()
        _handlers.update(saved)


def on[F: Handler](name: str) -> Callable[[F], F]:
    """Register `async def handler(payload)` for the event `name`.

    Handlers run after the emitting transaction commits, sequentially in registration
    order. A failing handler is logged and never affects the committed action or the
    other handlers. They run with no current context: a handler that needs the database
    must open its own `context(...)`. The payload may be a Model instance from a closed
    session, so its relationships are not loaded.
    """

    def decorator(fn: F) -> F:
        if not inspect.iscoroutinefunction(fn):
            raise ConfigurationError(f"Event handler for {name!r} must be an async function")
        _handlers.setdefault(name, []).append(fn)
        return fn

    return decorator


async def dispatch(events: list[tuple[str, Any]]) -> None:
    """Run the handlers for each event in order; log and swallow handler exceptions."""
    for name, payload in events:
        for handler in list(_handlers.get(name, [])):
            try:
                await handler(payload)
            except Exception:
                logger.exception("Event handler %s failed for %r", handler.__qualname__, name)
