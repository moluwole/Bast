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
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final

from starlette.types import ASGIApp, Receive, Scope, Send

from bast.errors import ConfigurationError
from bast.graphql import PATH as GRAPHQL_PATH
from bast.mcp import PATH as MCP_PATH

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
