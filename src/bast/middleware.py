"""Request-layer middleware: ASGI middleware classes run around every request the app serves.

    app = Bast(
        modules=["shop"],
        middleware=[
            RequestId,                                       # a class: called as RequestId(app)
            Middleware(GZipMiddleware, minimum_size=1000),   # with options
            Middleware(BodyLimit, doors=("rest",), max_bytes=1_000_000),  # only for REST paths
        ],
    )

Given to `Bast(...)`, or else as `middleware` in `config/app.py` (read as `features` is). The first
listed is the outermost. Feature modules add theirs to `Hooks.middleware`; those wrap the whole
app, outside its server-error handling (so they see its JSON 500s), and outside the app's own,
which sit inside it, outside routing.

`doors=` limits a middleware to HTTP requests for those doors' paths (`DOORS`); every other scope,
the lifespan included, bypasses it. Without it a middleware sees every scope, as ASGI middleware does.

Action-layer middleware: async functions run around each action a door runs (each REST request, each
GraphQL root field, each MCP tool call), after the caller is resolved and the input read, before the
pipeline:

    async def log_calls(call: ActionCall, call_next):
        started = time.perf_counter()
        try:
            return await call_next()
        finally:
            logger.info("%s via %s took %.3fs", call.action, call.via, time.perf_counter() - started)

    app = Bast(modules=["shop"], action_middleware=[log_calls])

Given to `Bast(...)`, or else as `action_middleware` in `config/app.py`. The first listed is the
outermost; feature modules' (`Hooks.action_middleware`) sit outside the app's. `call_next()` is awaited
exactly once and its value (opaque: the door's own) returned unchanged. To refuse, raise a `BastError`
before calling it: the door answers it as it answers the pipeline's, and it is not audited. Pipeline
errors pass through `call_next()` and must be re-raised. Misuse (`run_chain`): a second `call_next()`,
never calling it, or swallowing the action's error is a `ConfigurationError` (a 500); returning another
value after a successful call is logged and the action's own result answered. Jobs and actions run from
code (`run_action`) are not wrapped. In REST and MCP the request holds its database connection while
action middleware runs: keep it quick, and never open a `bast.context(...)` in it.
"""

import inspect
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final

from starlette.types import ASGIApp, Receive, Scope, Send

from bast._context import Actor, Via
from bast.errors import ConfigurationError
from bast.graphql import PATH as GRAPHQL_PATH
from bast.mcp import PATH as MCP_PATH

logger = logging.getLogger("bast.middleware")

DOORS: Final = ("rest", "graphql", "mcp", "storage", "health")
"""The door names `Middleware(doors=...)` accepts."""

# Each door's paths: (exact paths, path prefixes).
_DOOR_PATHS: Final[Mapping[str, tuple[frozenset[str], tuple[str, ...]]]] = {
    "rest": (frozenset({"/api"}), ("/api/",)),
    "graphql": (frozenset({GRAPHQL_PATH}), ()),
    "mcp": (frozenset({MCP_PATH}), ()),
    "storage": (frozenset(), ("/storage/",)),
    "health": (frozenset({"/health"}), ()),
}


@dataclass(frozen=True, init=False)
class Middleware:
    """One request middleware: `cls(app, **options)` is the ASGI app wrapping the rest of the stack.

    `doors`: the door names (`DOORS`) it runs for, or None for every scope. The keyword is Bast's own
    and is not passed to `cls`.
    """

    cls: Callable[..., ASGIApp]
    doors: frozenset[str] | None
    options: Mapping[str, Any] = field(hash=False)

    def __init__(self, cls: Callable[..., ASGIApp], /, *, doors: Iterable[str] | None = None, **options: Any) -> None:
        if isinstance(doors, str):
            raise ConfigurationError(f"Middleware {_name(cls)}: doors must be a list of door names, not the string {doors!r}")
        if doors is not None:
            doors = tuple(doors)
            for door in doors:
                if not isinstance(door, str):  # pyright: ignore[reportUnnecessaryIsInstance]  # untyped callers
                    raise ConfigurationError(f"Middleware {_name(cls)}: each door must be a door name, got {door!r}")
        object.__setattr__(self, "cls", cls)
        object.__setattr__(self, "doors", None if doors is None else frozenset(doors))
        object.__setattr__(self, "options", MappingProxyType(dict(options)))

    def __repr__(self) -> str:
        parts = [_name(self.cls)]
        if self.doors is not None:
            parts.append(f"doors={tuple(sorted(self.doors))!r}")
        parts.extend(f"{key}={value!r}" for key, value in self.options.items())
        return f"Middleware({', '.join(parts)})"


def request_middleware(entries: Sequence[object], served_doors: frozenset[str]) -> list[Middleware]:
    """`entries` as `Middleware`, a class becoming `Middleware(cls)`; a ConfigurationError naming the
    entry for one that is neither, a `cls` that is not callable, or a door unknown or not served."""
    if isinstance(entries, str):
        raise ConfigurationError(f"middleware must be a list of middleware classes, got {entries!r}")
    checked: list[Middleware] = []
    for entry in entries:
        if isinstance(entry, Middleware):
            middleware = entry
        elif isinstance(entry, type):
            middleware = Middleware(entry)
        else:
            raise ConfigurationError(
                f"middleware entry {entry!r} is neither an ASGI middleware class nor a bast.Middleware"
            )
        if not callable(middleware.cls):
            raise ConfigurationError(f"middleware entry {middleware!r}: {middleware.cls!r} is not callable")
        if middleware.doors is not None:
            if not middleware.doors:
                raise ConfigurationError(f"middleware entry {middleware!r}: doors is empty, so it would never run")
            for door in sorted(middleware.doors):
                if door not in DOORS:
                    raise ConfigurationError(
                        f"middleware entry {middleware!r}: unknown door {door!r} (doors are {', '.join(DOORS)})"
                    )
                if door not in served_doors:
                    raise ConfigurationError(
                        f"middleware entry {middleware!r}: door {door!r} is not served by this app (its feature is off)"
                    )
        checked.append(middleware)
    return checked


def wrap(app: ASGIApp, middleware: Middleware) -> ASGIApp:
    """`app` wrapped in `middleware` (built now, so a failing constructor raises at build)."""
    if middleware.doors is None:
        return middleware.cls(app, **middleware.options)
    return _Scoped(app, middleware=middleware)


class _Scoped:
    """Sends HTTP and WebSocket scopes whose path belongs to one of `middleware.doors` through it,
    every other scope (the lifespan included) straight to `app`."""

    def __init__(self, app: ASGIApp, *, middleware: Middleware) -> None:
        assert middleware.doors is not None
        self.app = app
        self.wrapped: ASGIApp = middleware.cls(app, **middleware.options)
        self.exact: frozenset[str] = frozenset(path for door in middleware.doors for path in _DOOR_PATHS[door][0])
        self.prefixes = tuple(prefix for door in sorted(middleware.doors) for prefix in _DOOR_PATHS[door][1])

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket") and self._matches(_route_path(scope)):
            await self.wrapped(scope, receive, send)
        else:
            await self.app(scope, receive, send)

    def _matches(self, path: str) -> bool:
        return path in self.exact or path.startswith(self.prefixes)


def _route_path(scope: Scope) -> str:
    """The path the router matches: `scope["path"]` without the `root_path` (as Starlette's routing does)."""
    path: str = scope["path"]
    root_path: str = scope.get("root_path", "")
    if not root_path or not path.startswith(root_path):
        return path
    if path == root_path:
        return ""
    return path[len(root_path) :] if path[len(root_path)] == "/" else path


def _name(cls: object) -> str:
    return getattr(cls, "__qualname__", None) or repr(cls)


# --- the action layer -------------------------------------------------------------------------------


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

    returned = await middleware(call, call_next)
    if not called:
        raise ConfigurationError(f"action middleware {_name(middleware)} returned without calling call_next()")
    if not outcome:
        raise ConfigurationError(f"action middleware {_name(middleware)} swallowed the action's error")
    if returned is not outcome[0]:
        logger.error(
            "action middleware %s returned a different value; the action's result was used", _name(middleware)
        )
    return outcome[0]
