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
_builtin_handlers: dict[str, list[Handler]] = {}


@contextmanager
def _registry_snapshot() -> Generator[None]:
    """Restore the handler registry on exit (test isolation); built-in handlers always survive."""
    saved = {name: list(fns) for name, fns in _handlers.items()}
    try:
        yield
    finally:
        _handlers.clear()
        _handlers.update(saved)
        for name, fns in _builtin_handlers.items():
            registered = _handlers.setdefault(name, [])
            for fn in fns:
                if fn not in registered:
                    registered.insert(0, fn)


def register_builtin(name: str, handler: Handler) -> None:
    """Framework-internal: register a built-in handler (e.g. auth mail); it survives test snapshots."""
    if not inspect.iscoroutinefunction(handler):
        raise ConfigurationError(f"Event handler for {name!r} must be an async function")
    builtins = _builtin_handlers.setdefault(name, [])
    if handler in builtins:
        return
    builtins.append(handler)
    _handlers.setdefault(name, []).append(handler)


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
                # A functools.partial or callable object has no __qualname__.
                label = getattr(handler, "__qualname__", None) or repr(handler)
                logger.exception("Event handler %s failed for %r", label, name)
