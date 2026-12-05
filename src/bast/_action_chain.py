"""The action layer's chain: `ActionCall`, the `ActionMiddleware` shape, the build check and `run_chain`.

Kept apart from `bast.middleware` (which re-exports it, and documents the rules) because it imports no
door: `bast.doors` runs the chain, and `bast.middleware` imports the doors' paths.

The rules `_layer` enforces, per middleware: `call_next()` at most once (a second call raises before the
action runs again); never calling it, or swallowing the action's error, is a ConfigurationError; after a
successful `call_next()`, returning another value or raising an `Exception` is logged and the action's
own result answered (it has committed and been audited as succeeded). A `BaseException` (a cancellation)
always propagates.
"""

import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from bast._context import Actor, Via
from bast.errors import ConfigurationError

logger = logging.getLogger("bast.middleware")


@dataclass(frozen=True)
class ActionCall:
    """One action a door is about to run, as action middleware sees it."""

    action: str
    """The action's name."""
    via: Via
    """The door: "rest", "graphql" or "tool"."""
    actor: Actor
    organization_id: int | None
    """The resolved caller: who, and in which organization."""
    headers: Mapping[str, str]
    """The request's headers, read-only, lower-case names."""
    client: str | None
    """The client's address as the server saw it (no proxy headers are read); None when unknown."""
    input: Mapping[str, Any]
    """The raw input as the door read it, read-only (nested values are not frozen: do not change them)."""


type CallNext = Callable[[], Awaitable[Any]]
"""Runs the rest of the chain and the action; awaited exactly once, its value returned unchanged."""

type ActionMiddleware = Callable[[ActionCall, CallNext], Awaitable[Any]]
"""An async function (or object with an async `__call__`) taking the call and `call_next`."""


def action_middleware(entries: Sequence[object]) -> tuple[ActionMiddleware, ...]:
    """`entries`, each checked: an async function (or an object whose `__call__` is one) taking two
    positional arguments; a ConfigurationError naming the first that is not."""
    if isinstance(entries, str):
        raise ConfigurationError(f"action_middleware must be a list of async functions, got {entries!r}")
    for entry in entries:
        _check_action_entry(entry)
    return tuple(entries)  # pyright: ignore[reportReturnType]  # each checked above


def _check_action_entry(entry: object) -> None:
    function: object = entry
    if not inspect.iscoroutinefunction(entry) and not isinstance(entry, type):
        function = getattr(entry, "__call__", None)  # an object whose __call__ is async
    if not inspect.iscoroutinefunction(function):
        raise ConfigurationError(
            f"action middleware {entry!r} is not an async function (or an object with an async __call__)"
        )
    assert callable(function)
    try:
        inspect.signature(function).bind(None, None)
    except (TypeError, ValueError):
        raise ConfigurationError(
            f"action middleware {_name(entry)} must accept two positional arguments: (call, call_next)"
        ) from None


async def run_chain(entries: Sequence[ActionMiddleware], call: ActionCall, action: CallNext) -> Any:
    """`action()` run inside `entries`, the first the outermost; what it returned (see the rules above)."""

    async def at(index: int) -> Any:
        if index == len(entries):
            return await action()
        return await _layer(entries[index], call, lambda: at(index + 1))

    return await at(0)


async def _layer(middleware: ActionMiddleware, call: ActionCall, inner: CallNext) -> Any:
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
    except Exception:
        if not outcome:
            raise  # nothing succeeded yet: a refusal, the pipeline's own error, or misuse before the action ran
        # The action committed and was audited as succeeded: its result is answered, never an error.
        logger.exception(
            "action middleware %s raised after the action succeeded; the action's result was used", _name(middleware)
        )
        return outcome[0]
    if not called:
        raise ConfigurationError(f"action middleware {_name(middleware)} returned without calling call_next()")
    if not outcome:
        raise ConfigurationError(f"action middleware {_name(middleware)} swallowed the action's error")
    if returned is not outcome[0]:
        logger.error(
            "action middleware %s returned a different value; the action's result was used", _name(middleware)
        )
    return outcome[0]


def _name(entry: object) -> str:
    return getattr(entry, "__qualname__", None) or repr(entry)
