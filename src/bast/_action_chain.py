"""The action layer's chain: `ActionCall`, the `ActionMiddleware` shape, the build check and `run_chain`.

Kept apart from `bast.middleware` (which re-exports it, and documents the rules) because it imports no
door: `bast.doors` runs the chain, and `bast.middleware` imports the doors' paths.

The rules `_layer` enforces, per middleware: `call_next()` at most once (a second call raises before the
action runs again); never calling it, or swallowing the action's error, is a ConfigurationError; after a
successful `call_next()`, returning another value is logged and the action's own result answered. An
`Exception` raised after a successful `call_next()` is logged and the action's own result answered when
the action mutates (it has committed and been audited as succeeded); on a read (`mutates = False`,
nothing committed) a `BastError` propagates, answered as a refusal, and any other `Exception` is logged
and the result answered. A `BaseException` (a cancellation) always propagates.

`PASSED` and `take_passed` are how the limiter (feature middleware) hands a `refuse="pass"` result to the action it is
about to run: middleware cannot reach the `Context`, which `run_action` builds after the chain. The limiter sets
`PASSED` around `call_next()`, naming the call it is for; `run_action` takes it as it builds that call's Context,
clearing it. Any other call on the way (one an app middleware runs before `call_next()`, one the action runs from
`handle`, an internal or job call) is not the named one, or comes after it was taken, and sees None. Here, in the
kernel, because `bast.pipeline` reads it and the kernel loads no feature module.
"""

import contextvars
import inspect
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from bast._context import Actor, Via
from bast.errors import BastError, ConfigurationError

if TYPE_CHECKING:
    from bast.rate_limits.limits import RateLimitResult

logger = logging.getLogger("bast.middleware")

PASSED: Final[contextvars.ContextVar["tuple[str, str, RateLimitResult] | None"]] = contextvars.ContextVar(
    "bast_rate_limited", default=None
)
"""(action name, door, result) for the call the limiter let through over a "pass" limit; None otherwise."""


def take_passed(action: str, via: str) -> "RateLimitResult | None":
    """The result handed to the call of `action` through `via`, cleared as it is read; None for any other call."""
    handed = PASSED.get()
    if handed is None or handed[:2] != (action, via):
        return None
    PASSED.set(None)
    return handed[2]


@dataclass(frozen=True)
class ActionCall:
    """One action a door is about to run, as action middleware sees it."""

    action: str
    """The action's name."""
    via: Via
    """The door: "rest", "graphql", "tool", "websocket", or "page" (an action a `bast.views` page runs)."""
    actor: Actor
    organization_id: int | None
    """The resolved caller: who, and in which organization."""
    headers: Mapping[str, str] = field(repr=False)
    """The request's headers, read-only, lower-case names (left out of `repr`: they carry credentials)."""
    client: str | None = field(repr=False)
    """The peer as the ASGI server reported it (behind a reverse proxy, the proxy); None when unknown. For
    the client's address use `client_address`."""
    client_address: str | None = field(repr=False)
    """The client's address after `TRUSTED_PROXIES`: `client`, or when that is a trusted proxy the address it
    forwarded (`TRUSTED_PROXY_HEADER`). What the action sees as `ctx.client_address` and rate limits count."""
    input: Mapping[str, Any] = field(repr=False)
    """The raw input as the door read it, read-only (nested values are not frozen: do not change them); left
    out of `repr`."""


type CallNext = Callable[[], Awaitable[Any]]
"""Runs the rest of the chain and the action; awaited exactly once, its value returned unchanged."""

type ActionMiddleware = Callable[[ActionCall, CallNext], Awaitable[Any]]
"""An async function (or object with an async `__call__`) taking the call and `call_next`."""


def action_middleware(entries: Iterable[object]) -> tuple[ActionMiddleware, ...]:
    """`entries` (a list, tuple or other iterable, a generator included), each checked: an async function
    (or an object whose `__call__` is one) taking two positional arguments; a ConfigurationError naming
    the first that is not, or for a single entry given bare."""
    if isinstance(entries, (str, bytes, type)) or not hasattr(entries, "__iter__"):
        raise ConfigurationError(f"action_middleware must be a list of async functions, got {_name(entries)}")
    checked = tuple(entries)  # once: a generator is consumed by reading it
    for entry in checked:
        _check_action_entry(entry)
    return checked  # pyright: ignore[reportReturnType]  # each checked above


def _check_action_entry(entry: object) -> None:
    function: object = entry
    if not inspect.iscoroutinefunction(entry) and not isinstance(entry, type):
        function = getattr(entry, "__call__", None)  # an object whose __call__ is async
    if not inspect.iscoroutinefunction(function):
        raise ConfigurationError(
            f"action middleware {entry!r} is not an async function (or an object with an async __call__)"
        )
    assert callable(function)
    from bast._annotations import signature  # on use: the kernel takes no feature module at import

    try:
        signature(function).bind(None, None)
    except (TypeError, ValueError):
        raise ConfigurationError(
            f"action middleware {_name(entry)} must accept two positional arguments: (call, call_next)"
        ) from None


async def run_chain(
    entries: Sequence[ActionMiddleware], call: ActionCall, action: CallNext, *, mutates: bool
) -> Any:
    """`action()` run inside `entries`, the first the outermost; what it returned (see the rules above).
    `mutates`: the action's `spec.mutates` (a late refusal on a read is answered, on a write logged)."""

    async def at(index: int) -> Any:
        if index == len(entries):
            return await action()
        return await _layer(entries[index], call, lambda: at(index + 1), mutates=mutates)

    return await at(0)


async def _layer(middleware: ActionMiddleware, call: ActionCall, inner: CallNext, *, mutates: bool) -> Any:
    called = False
    outcome: list[Any] = []  # [value] once `inner` succeeded

    async def call_next() -> Any:
        nonlocal called
        if called:
            raise ConfigurationError(f"action middleware {_name(middleware)} called call_next() twice")
        called = True
        value = await inner()
        outcome.append(value)
        return value

    try:
        returned = await middleware(call, call_next)
    except Exception as exc:
        if not outcome:
            raise  # nothing succeeded yet: a refusal, the pipeline's own error, or misuse before the action ran
        if not mutates and isinstance(exc, BastError):
            raise  # a read committed nothing: a late refusal fails closed
        # A write committed and was audited as succeeded: its result is answered, never an error.
        logger.exception(
            "action middleware %s raised after action %s succeeded (actor %s %s); the action's result was used",
            _name(middleware),
            call.action,
            call.actor.type,
            call.actor.id,
        )
        return outcome[0]
    if not called:
        raise ConfigurationError(f"action middleware {_name(middleware)} returned without calling call_next()")
    if not outcome:
        raise ConfigurationError(f"action middleware {_name(middleware)} swallowed the action's error")
    if returned is not outcome[0]:
        logger.error(
            "action middleware %s returned a different value for action %s (actor %s %s); the action's result was used",
            _name(middleware),
            call.action,
            call.actor.type,
            call.actor.id,
        )
    return outcome[0]


def _name(entry: object) -> str:
    return getattr(entry, "__qualname__", None) or repr(entry)
