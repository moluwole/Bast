"""In-process domain events, delivered after the emitting transaction commits."""

import copy
import enum
import inspect
import json
import logging
import math
from collections.abc import Awaitable, Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, overload

from bast.errors import AUDITED_NAME_LENGTH, ConfigurationError, InvalidInput, PolicyDenied, Unauthenticated

if TYPE_CHECKING:
    from bast._context import Actor, Context
    from bast.actors import ActorRef
    from bast.jobs.job import Job
    from bast.models.base import Model

logger = logging.getLogger("bast.events")

Handler = Callable[[Any], Awaitable[None]]

_handlers: dict[str, list[Handler]] = {}
_builtin_handlers: dict[str, list[Handler]] = {}
_first_handlers: dict[str, list[Handler]] = {}
"""Built-in handlers that run before every other handler of a dispatch (`register_builtin(..., first=True)`)."""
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


CREDENTIALS_CHANGED: Final = "bast.auth.credentials_changed"
"""Emitted (by `bast.auth`) when an actor's credential stops working: an API key revoked or rotated, a user
signed out everywhere. Payload: `{"actor_type": ..., "actor_id": ...}`. The realtime door re-checks their
open connections on it. Defined here, once, so the emitter and the listener cannot drift apart."""

QUEUED_EVENT: Final = "bast.events.queued"
"""The internal event `Context.emit` raises, once per queued handler, to carry a `Delivery`."""


@dataclass(frozen=True)
class Delivery:
    """One queued handler's share of one emitted event: who emitted it, where, and the encoded payload."""

    handler: QueuedHandler
    actor: "Actor"
    organization_id: int | None
    payload: dict[str, Any]
    """The payload as `encode_payload` made it: never a model's field values."""

    @property
    def ref(self) -> "ActorRef":
        from bast.actors import ref_of  # bast.actors imports bast._context, which imports this module

        return ref_of(self.actor, self.organization_id)


def _refuse(where: str, what: str) -> ConfigurationError:
    return ConfigurationError(
        f"{where} cannot be queued: it holds {what}. A queued handler's payload is a saved model or plain JSON"
    )


MAX_PAYLOAD_DEPTH: Final = 100
"""How many lists and dicts deep a queued handler's JSON payload may nest; deeper is refused at emit."""

_PLAIN_SCALARS: Final = frozenset({str, int, float, bool, type(None)})


def _too_deep(where: str) -> ConfigurationError:
    return ConfigurationError(
        f"{where} cannot be queued: it is nested too deeply (more than {MAX_PAYLOAD_DEPTH} lists or dicts)"
    )


def _check_json(value: Any, where: str, seen: set[int], model: "type[Model]", depth: int = 0) -> None:
    """ConfigurationError unless `value` is JSON that survives a round trip unchanged: str keys only,
    lists but no tuples, no models (`model` is `bast.models.base.Model`), at most `MAX_PAYLOAD_DEPTH`
    lists and dicts deep (`depth` of them hold `value`). Names the kind of thing refused, never its value."""
    if type(value) in _PLAIN_SCALARS:  # the common case; an enum member's type is its enum, never one of these
        return
    if isinstance(value, enum.Enum):
        raise _refuse(where, f"an enum member of type {type(value).__name__}; emit its .value")
    if isinstance(value, (str, bool, int, float)):  # a subclass of one, which JSON carries as its base
        return
    if isinstance(value, model):
        raise _refuse(where, "a model nested inside another value")
    if not isinstance(value, (dict, list)):
        raise _refuse(where, f"a {type(value).__name__}" + (" (use a list)" if isinstance(value, tuple) else ""))
    container: dict[Any, Any] | list[Any] = value  # pyright: ignore[reportUnknownVariableType]
    if id(container) in seen:
        raise _refuse(where, "a circular reference")
    depth += 1
    if depth > MAX_PAYLOAD_DEPTH:
        raise _too_deep(where)
    seen.add(id(container))
    if isinstance(container, dict):
        for key, item in container.items():
            if not isinstance(key, str):
                raise _refuse(where, f"a dict key of type {type(key).__name__}; keys must be strings")
            _check_json(item, where, seen, model, depth)
    else:
        for item in container:
            _check_json(item, where, seen, model, depth)
    seen.discard(id(container))


def encode_payload(payload: Any, event: str | None = None) -> dict[str, Any]:
    """The storable form of an event payload: a saved model becomes `{"model": <class name>, "id": <id>}`
    (its fields are never copied), anything else must be strict JSON and becomes `{"json": value}`.

    ConfigurationError for an unsaved model, a model nested in a list or dict, or any value JSON cannot
    carry (a datetime, a set, NaN), or nested more than `MAX_PAYLOAD_DEPTH` lists and dicts deep. The
    message names the event and the kind of value, never the value.
    """
    from bast.models.base import Model

    where = f"the payload of event {event!r}" if event is not None else "an event payload"
    if isinstance(payload, Model):
        if getattr(payload, "id", None) is None:  # typed int, but None until the first save
            raise ConfigurationError(f"{where} is an unsaved {type(payload).__name__}: save it before emitting")
        return {"model": type(payload).__name__, "id": payload.id}
    try:
        _check_json(payload, where, set(), Model)
        return {"json": json.loads(json.dumps(payload, allow_nan=False))}
    except RecursionError:  # a backstop: the depth cap refuses a payload long before Python's limit
        raise _too_deep(where) from None
    except ValueError:
        raise _refuse(where, "NaN or infinity") from None


async def decode_payload(encoded: dict[str, Any]) -> Any:
    """The payload `encode_payload` stored: JSON as it was, a model reloaded in the current context.

    NotFound when the record has gone or is outside the context's organization; ConfigurationError for
    a model that is no longer registered; InvalidInput for anything that is not an encoded payload.
    """
    from bast.models.registry import models

    if not isinstance(encoded, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise InvalidInput("The queued event's payload is malformed")
    if set(encoded) == {"json"}:
        return encoded["json"]
    if set(encoded) == {"model", "id"}:
        key, record_id = encoded["model"], encoded["id"]
        if not isinstance(key, str) or isinstance(record_id, bool) or not isinstance(record_id, int):
            raise InvalidInput("The queued event's payload is malformed")
        model = models.get(key)
        if model is None:
            raise ConfigurationError(f"A queued event's payload names the unknown model {key!r}")
        return await model.find_or_fail(record_id)
    raise InvalidInput("The queued event's payload is malformed")


_NO_DELIVERIES: Final[tuple[tuple[str, Delivery], ...]] = ()


def deliveries(
    name: str, payload: Any, actor: "Actor", organization_id: int | None
) -> Sequence[tuple[str, Delivery]]:
    """The internal events to raise for `name`: one per queued handler, sharing one encoding of `payload`.

    Empty (one shared empty tuple, and nothing encoded) when the event has no queued handler. With the
    `jobs` feature, a ConfigurationError when the handler job's inputs (the encoded payload) are larger
    than `JOB_PAYLOAD_MAX_BYTES`: the queue and every attempt's audit entry would store them whole, and
    the job is only queued after the commit, where a refusal could only be logged. So it is refused here,
    and the emitting action rolls back. The message gives the sizes, never the payload.
    """
    handlers = _queued.get(name)
    if not handlers:
        return _NO_DELIVERIES
    encoded = encode_payload(payload, name)
    _check_payload_size(name, encoded)
    return [(QUEUED_EVENT, Delivery(handler, actor, organization_id, encoded)) for handler in handlers]


def _check_payload_size(name: str, encoded: dict[str, Any]) -> None:
    """ConfigurationError if, with `jobs` on, a queued handler's job inputs would exceed `JOB_PAYLOAD_MAX_BYTES`,
    measured as `bast.jobs.job._prepare` measures them (compact UTF-8 JSON). Without `jobs` nothing is stored."""
    from bast.hooks import get_hooks
    from bast.settings import get_settings

    if get_hooks().jobs is None:
        return
    size = len(json.dumps({"payload": encoded}, separators=(",", ":"), ensure_ascii=False).encode())
    limit = get_settings().job_payload_max_bytes
    if size > limit:
        raise ConfigurationError(
            f"the payload of event {name!r} cannot be queued: it is {size} bytes as JSON, over "
            f"JOB_PAYLOAD_MAX_BYTES ({limit}). Emit a saved model or a smaller value"
        )


async def _deliver(delivery: Delivery) -> None:
    """Built-in handler of `QUEUED_EVENT`: hand the delivery to the job queue, or run it here.

    With jobs the handler's job is queued as the emitter (`bast.jobs.events.enqueue_delivery`).

    Without jobs the emitter is looked up again first (`bast.actors.resolve_actor`), as a job's actor is:
    one that is no longer allowed to act (deactivated, say: Unauthenticated or PolicyDenied) skips the
    handler with a warning. Otherwise the handler runs in a context of its own as the emitter, in the
    emitter's organization, after the emitting transaction committed, with its own copy of the payload
    (no handler sees another's changes); a failure is logged (never the payload) and swallowed, as for
    a plain handler. Its writes are audited under the handler's job name.
    """
    from bast._context import open_context
    from bast.actors import resolve_actor
    from bast.hooks import get_hooks

    if get_hooks().jobs is not None:
        # bast.jobs imports this module. enqueue_delivery logs and swallows its own failures; if the import
        # itself fails, `dispatch` logs and swallows that, as for any handler.
        from bast.jobs.events import enqueue_delivery

        await enqueue_delivery(delivery)
        return
    label = delivery.handler.job_name
    try:
        try:
            actor = await resolve_actor(delivery.ref)
        except (Unauthenticated, PolicyDenied) as exc:
            logger.warning("Event handler %s skipped for %r: %s", label, delivery.handler.event, type(exc).__name__)
            return
        async with open_context(
            actor=actor,
            org=delivery.organization_id,
            via="internal",
            label=label,
            defer_events=False,
            read_only=False,
            audit_writes=True,
        ) as ctx:
            payload = await decode_payload(delivery.payload)
            if "json" in delivery.payload:  # one decoded value per handler, so none sees another's changes
                payload = copy.deepcopy(payload)
            await delivery.handler.handler(ctx, payload)
    except Exception:
        logger.exception("Event handler %s failed for %r", label, delivery.handler.event)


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


def register_builtin(name: str, handler: Handler, *, first: bool = False) -> None:
    """Framework-internal: register a built-in handler (e.g. auth mail); it survives test snapshots.

    `first`: it runs for each `name` event of a dispatch before any other handler of that dispatch runs (in
    event order among themselves), and not again with the rest. The realtime re-checks use it, so the broker
    gets a commit's re-checks before its data, whatever order the commit emitted them in. The order holds within
    one `dispatch` (one commit's events, or one chunk's in a job's `chunks` loop); separate dispatches run one
    after another anyway."""
    if not inspect.iscoroutinefunction(handler):
        raise ConfigurationError(f"Event handler for {name!r} must be an async function")
    if first:
        early = _first_handlers.setdefault(name, [])
        if handler not in early:
            early.append(handler)
        return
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
    session, so only the relationships its query loaded can be read.

    With `queued=True` the handler is `async def handler(ctx, payload)` and runs as its own
    job (named `event.<name>.<function name>`, or `job_name`) on `queue`, with `retries`,
    `backoff` and `timeout` (see `bast.jobs.job.Job`). Those options need `queued=True`.

    With `jobs` on the job is queued after the commit, as the user who raised the event; with `jobs`
    off the handler runs in-process after the commit, once, in a context opened as that user, and a
    failure is logged and swallowed. Its payload is a saved model (reloaded fresh by id; NotFound if it
    is gone) or plain JSON. The worker must import the handler's module.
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
        from bast._annotations import signature  # on use: the kernel takes no feature module at import

        # Only narrows the types: the queued path above always sets all four.
        assert queue is not None and retries is not None and backoff is not None and timeout is not None
        parameters = list(signature(fn).parameters.values())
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
    """Run the handlers for each event in order; log and swallow handler exceptions. Built-in handlers
    registered `first` run before all of them, for every event they handle (`register_builtin`)."""
    if _first_handlers:
        for name, payload in events:
            for handler in _first_handlers.get(name, ()):
                await _run(handler, name, payload)
    for name, payload in events:
        for observer in list(_observers):
            try:
                observer(name, payload)
            except Exception:
                label = getattr(observer, "__qualname__", None) or repr(observer)
                logger.exception("Event observer %s failed for %r", label, name)
        for handler in list(_handlers.get(name, [])):
            await _run(handler, name, payload)


async def _run(handler: Handler, name: str, payload: Any) -> None:
    try:
        await handler(payload)
    except Exception:
        # A functools.partial or callable object has no __qualname__.
        label = getattr(handler, "__qualname__", None) or repr(handler)
        logger.exception("Event handler %s failed for %r", label, name)


register_builtin(QUEUED_EVENT, _deliver)
