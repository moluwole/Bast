"""In-process domain events, delivered after the emitting transaction commits."""

import inspect
import logging
import math
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, overload

from bast.errors import AUDITED_NAME_LENGTH, ConfigurationError

if TYPE_CHECKING:
    from bast._context import Context
    from bast.jobs.job import Job

logger = logging.getLogger("bast.events")

Handler = Callable[[Any], Awaitable[None]]

_handlers: dict[str, list[Handler]] = {}
_builtin_handlers: dict[str, list[Handler]] = {}
_observers: list[Callable[[str, Any], None]] = []


@dataclass(frozen=True)
class QueuedHandler:
    """A handler registered with `on(name, queued=True)`, and the job generated for it."""

    event: str
    handler: Callable[["Context", Any], Awaitable[None]]
    job: "type[Job]"

    @property
    def job_name(self) -> str:
        from bast.actions import spec_for

        return spec_for(self.job).name


_queued: dict[str, list[QueuedHandler]] = {}


def queued_handlers(name: str) -> list[QueuedHandler]:
    """The queued handlers of the event `name`, in registration order."""
    return list(_queued.get(name, []))


@contextmanager
def _registry_snapshot() -> Generator[None]:
    """Restore the handler registry on exit (test isolation); built-in handlers always survive."""
    saved = {name: list(fns) for name, fns in _handlers.items()}
    saved_queued = {name: list(items) for name, items in _queued.items()}
    try:
        yield
    finally:
        _queued.clear()
        _queued.update(saved_queued)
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


@overload
def on[F: Handler](name: str, *, queued: Literal[False] = False) -> Callable[[F], F]: ...


@overload
def on[F: Callable[[Any, Any], Awaitable[None]]](
    name: str,
    *,
    queued: Literal[True],
    queue: str | None = None,
    retries: int | None = None,
    backoff: float | None = None,
    timeout: float | None = None,
    job_name: str | None = None,
) -> Callable[[F], F]: ...


@overload
def on(
    name: str,
    *,
    queued: bool,
    queue: str | None = None,
    retries: int | None = None,
    backoff: float | None = None,
    timeout: float | None = None,
    job_name: str | None = None,
) -> Callable[[Any], Any]: ...


def on(
    name: str,
    *,
    queued: bool = False,
    queue: str | None = None,
    retries: int | None = None,
    backoff: float | None = None,
    timeout: float | None = None,
    job_name: str | None = None,
) -> Callable[[Any], Any]:
    """Register `async def handler(payload)` for the event `name`.

    Handlers run after the emitting transaction commits, sequentially in registration
    order. A failing handler is logged and never affects the committed action or the
    other handlers. They run with no current context: a handler that needs the database
    must open its own `context(...)`. The payload may be a Model instance from a closed
    session, so its relationships are not loaded.

    With `queued=True` the handler is `async def handler(ctx, payload)` and runs as its own
    job (named `event.<name>.<function name>`, or `job_name`) on `queue`, with `retries`,
    `backoff` and `timeout` (see `bast.jobs.job.Job`). Those options need `queued=True`.
    """
    given = {
        key: value
        for key, value in (
            ("queue", queue),
            ("retries", retries),
            ("backoff", backoff),
            ("timeout", timeout),
            ("job_name", job_name),
        )
        if value is not None
    }
    if not queued and given:
        raise ConfigurationError(f"on({name!r}): {', '.join(given)} need queued=True")
    if queued:
        queue = "events" if queue is None else queue
        retries = 3 if retries is None else retries
        backoff = 5.0 if backoff is None else backoff
        timeout = 300.0 if timeout is None else timeout
        _check_job_options(name, queue, retries, backoff, timeout, job_name)

    def decorator(fn: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
        if not inspect.iscoroutinefunction(fn):
            raise ConfigurationError(f"Event handler for {name!r} must be an async function")
        if not queued:
            _handlers.setdefault(name, []).append(fn)
            return fn
        # Only narrows the types: the queued path above always sets all four.
        assert queue is not None and retries is not None and backoff is not None and timeout is not None
        parameters = list(inspect.signature(fn).parameters.values())
        takes_ctx_and_payload = len(parameters) == 2 and all(
            p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) for p in parameters
        )
        if not takes_ctx_and_payload:
            raise ConfigurationError(f"A queued handler for {name!r} must take (ctx, payload)")
        from bast.actions import registry
        from bast.jobs.events import build_handler_job

        default_name = f"event.{name}.{getattr(fn, '__name__', None) or repr(fn)}"
        resolved = job_name if job_name is not None else default_name
        if len(resolved) > AUDITED_NAME_LENGTH:
            raise ConfigurationError(
                f"The job name {resolved!r} is {len(resolved)} characters; at most {AUDITED_NAME_LENGTH}: "
                "pass a shorter job_name="
            )
        if resolved in registry:
            raise ConfigurationError(
                f"A job named {resolved!r} is already registered: "
                f"pass a distinct job_name= to on({name!r}, queued=True)"
            )
        job = build_handler_job(
            name, fn, job_name=resolved, queue=queue, retries=retries, backoff=backoff, timeout=timeout
        )
        _queued.setdefault(name, []).append(QueuedHandler(name, fn, job))
        return fn

    return decorator


def _is_finite(value: object) -> bool:
    """A real, finite number (a bool is not one)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _check_job_options(
    name: str, queue: str, retries: int, backoff: float, timeout: float, job_name: str | None
) -> None:
    """ConfigurationError for a queued handler's option that no job could run with."""
    where = f"on({name!r}, queued=True)"
    if not queue:
        raise ConfigurationError(f"{where}: queue must not be empty")
    if job_name is not None and not job_name:
        raise ConfigurationError(f"{where}: job_name must not be empty")
    if type(retries) is not int or retries < 0:
        raise ConfigurationError(f"{where}: retries must be an integer, 0 or more, not {retries!r}")
    if not _is_finite(backoff) or backoff < 0:
        raise ConfigurationError(f"{where}: backoff must be a finite number of seconds, 0 or more, not {backoff!r}")
    if not _is_finite(timeout) or timeout <= 0:
        raise ConfigurationError(f"{where}: timeout must be a finite number of seconds above 0, not {timeout!r}")


def observe(callback: Callable[[str, Any], None]) -> Callable[[], None]:
    """Test hook: call `callback(name, payload)` for every dispatched event, whatever its name.

    Observers run synchronously, in the order they were added, before the handlers of
    that event. An observer that raises is logged and swallowed, like a handler. They are
    not part of the registry snapshot, so remove them yourself. Returns a function that
    removes this observer (calling it again is harmless).
    """
    _observers.append(callback)

    def stop() -> None:
        if callback in _observers:
            _observers.remove(callback)

    return stop


async def dispatch(events: list[tuple[str, Any]]) -> None:
    """Run the handlers for each event in order; log and swallow handler exceptions."""
    for name, payload in events:
        for observer in list(_observers):
            try:
                observer(name, payload)
            except Exception:
                label = getattr(observer, "__qualname__", None) or repr(observer)
                logger.exception("Event observer %s failed for %r", label, name)
        for handler in list(_handlers.get(name, [])):
            try:
                await handler(payload)
            except Exception:
                # A functools.partial or callable object has no __qualname__.
                label = getattr(handler, "__qualname__", None) or repr(handler)
                logger.exception("Event handler %s failed for %r", label, name)
