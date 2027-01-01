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

`client_address(request)` gives a request middleware the client's address as actions see it
(`ctx.client_address`): the peer, or behind a proxy listed in `TRUSTED_PROXIES` the client it forwarded.

`doors=` limits a middleware to HTTP and WebSocket requests for those doors' paths (`DOORS`); every other scope,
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
errors pass through `call_next()` and must be re-raised. Misuse (`run_chain`): a second `call_next()`
raises a `ConfigurationError` before the action runs again; never calling it, or swallowing the action's
error, is a `ConfigurationError` (a 500); after a successful call, returning another value is logged and
the action's own result answered, and so is raising an exception, except a `BastError` on a read
(`mutates = False`, nothing committed), which the door answers. Action middleware is process-wide: the
last `Bast(...)` built in a process installs it. The
chain itself lives in `bast._action_chain` (it imports no door) and is re-exported here. Jobs and actions run from
code (`run_action`) are not wrapped. In REST and MCP the request holds its database connection while
action middleware runs: keep it quick, and never open a `bast.context(...)` in it.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final

from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Receive, Scope, Send

from bast._action_chain import ActionCall, ActionMiddleware, CallNext, action_middleware, run_chain
from bast.doors import ACTION_DOORS, shown_doors
from bast.errors import ConfigurationError
from bast.graphql import PATH as GRAPHQL_PATH
from bast.hooks import get_hooks
from bast.mcp import PATH as MCP_PATH
from bast.realtime import PATH as REALTIME_PATH

__all__ = [
    "DOORS",
    "ActionCall",
    "ActionMiddleware",
    "CallNext",
    "Middleware",
    "action_middleware",
    "client_address",
    "request_middleware",
    "run_chain",
    "wrap",
]

DOORS: Final = ("rest", "graphql", "mcp", "storage", "health", "realtime")
"""The door names `Middleware(doors=...)` accepts."""

# Each door's paths: (exact paths, path prefixes).
_DOOR_PATHS: Final[Mapping[str, tuple[frozenset[str], tuple[str, ...]]]] = {
    "rest": (frozenset({"/api"}), ("/api/",)),
    "graphql": (frozenset({GRAPHQL_PATH}), ()),
    "mcp": (frozenset({MCP_PATH}), ()),
    "storage": (frozenset(), ("/storage/",)),
    "health": (frozenset({"/health"}), ()),
    "realtime": (frozenset({REALTIME_PATH}), ()),
}


@dataclass(frozen=True, init=False)
class Middleware:
    """One request middleware: `cls(app, **options)` is the ASGI app wrapping the rest of the stack.

    `doors`: the door names (`DOORS`) it runs for, or None for every scope. The keyword is Bast's own
    and is not passed to `cls`. Its `repr` shows option names only (`secret_key=...`), never values.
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
        parts.extend(f"{key}=..." for key in self.options)  # names only: values may be secrets
        return f"Middleware({', '.join(parts)})"


def request_middleware(entries: Iterable[object], served_doors: frozenset[str]) -> list[Middleware]:
    """`entries` as `Middleware`, a class becoming `Middleware(cls)`; a ConfigurationError naming the
    entry for one that is neither, a `cls` that is not callable, or a door unknown or not served."""
    if not _is_list(entries):
        raise ConfigurationError(f"middleware must be a list of middleware classes, got {_shown(entries)}")
    checked: list[Middleware] = []
    for entry in tuple(entries):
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
                if door not in served_doors and door in ACTION_DOORS:  # an action door is only unserved when turned off
                    raise ConfigurationError(
                        f"middleware entry {middleware!r}: door {door!r} is turned off in this app ({shown_doors(served_doors)})"
                    )
                if door not in served_doors:
                    raise ConfigurationError(
                        f"middleware entry {middleware!r}: door {door!r} is not served by this app (its feature is off)"
                    )
        checked.append(middleware)
    return checked


def client_address(connection: HTTPConnection) -> str | None:
    """The client's address for `connection` (a Starlette `Request` or `WebSocket`), as the doors give actions
    (`Context.client_address`, `ActionCall.client_address`): the peer, or behind a proxy listed in
    `TRUSTED_PROXIES` the address it forwarded (`TRUSTED_PROXY_HEADER`). None when the server reported no peer.

    For request middleware; the app must be built (`Bast(...)` installs the trusted proxies)."""
    peer = connection.client.host if connection.client else None
    return get_hooks().client_addresses.resolve(peer, connection.headers)


def wrap(app: ASGIApp, middleware: Middleware) -> ASGIApp:
    """`app` wrapped in `middleware` (built now, so a failing constructor raises at build, as a
    ConfigurationError naming the entry)."""
    try:
        if middleware.doors is None:
            return middleware.cls(app, **middleware.options)
        return _Scoped(app, middleware=middleware)
    except Exception as exc:
        raise ConfigurationError(f"middleware entry {middleware!r} failed to build: {exc}") from exc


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


def _is_list(entries: object) -> bool:
    """True for a list, tuple or other iterable of entries; False for a single entry given bare (a string,
    a `Middleware`, a class) or anything not iterable."""
    if isinstance(entries, (str, bytes, Middleware, type)):
        return False
    return hasattr(entries, "__iter__")


def _shown(entries: object) -> str:
    """`entries` for an error message: a `Middleware`'s safe repr, else its name or repr."""
    return repr(entries) if isinstance(entries, Middleware) else _name(entries)


def _name(cls: object) -> str:
    return getattr(cls, "__qualname__", None) or repr(cls)

