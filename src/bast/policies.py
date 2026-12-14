"""Named policies (the one permission check every door uses) and per-model list scopes."""

import inspect
from collections.abc import Awaitable, Callable, Generator, Iterable
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from bast._context import Actor
from bast.errors import ConfigurationError, PolicyDenied

if TYPE_CHECKING:
    from bast.models.base import Model
    from bast.models.query import Query

type PolicyFn = Callable[[Actor, Any | None], bool | Awaitable[bool]]
type ScopeFn = Callable[[Actor, Any], Any]

_policies: dict[str, PolicyFn] = {}
_scopes: dict[type, list[ScopeFn]] = {}


def _public(actor: Actor, record: Any | None) -> bool:
    return True


def _authenticated(actor: Actor, record: Any | None) -> bool:
    return actor.type != "anonymous"


_BUILTINS: dict[str, PolicyFn] = {"public": _public, "authenticated": _authenticated}
_policies.update(_BUILTINS)


def register_builtin(name: str, fn: PolicyFn) -> None:
    """Framework-internal: register a built-in policy (e.g. from `bast.auth`); like "public", it survives test snapshots."""
    existing = _BUILTINS.get(name)
    if existing is not None and existing is not fn:
        raise ConfigurationError(f"Built-in policy {name!r} is already registered")
    if name in _policies and _policies[name] is not fn:
        raise ConfigurationError(f"Policy {name!r} is already registered")
    _BUILTINS[name] = fn
    _policies[name] = fn


@contextmanager
def _registry_snapshot() -> Generator[None]:
    """Restore the policy and scope registries on exit (test isolation); built-ins always survive."""
    saved_policies = dict(_policies)
    saved_scopes = {model: list(fns) for model, fns in _scopes.items()}
    try:
        yield
    finally:
        _policies.clear()
        _policies.update(saved_policies)
        _policies.update(_BUILTINS)
        _scopes.clear()
        _scopes.update(saved_scopes)


def policy[F: PolicyFn](name: str) -> Callable[[F], F]:
    """Register `fn(actor, record) -> bool` (sync or async) under `name`."""

    def decorator(fn: F) -> F:
        if name in _policies:
            raise ConfigurationError(f"Policy {name!r} is already registered")
        _policies[name] = fn
        return fn

    return decorator


def scope[M: "Model"](
    model: type[M],
) -> Callable[[Callable[[Actor, "Query[M]"], "Query[M]"]], Callable[[Actor, "Query[M]"], "Query[M]"]]:
    """Register `fn(actor, query) -> query` narrowing list results of `model`; scopes compose."""

    def decorator(fn: Callable[[Actor, "Query[M]"], "Query[M]"]) -> Callable[[Actor, "Query[M]"], "Query[M]"]:
        _scopes.setdefault(model, []).append(fn)
        return fn

    return decorator


def has_scopes(model: type) -> bool:
    """True if a policy scope is registered for `model`."""
    return bool(_scopes.get(model))


async def check(name: str, actor: Actor, record: Any | None = None) -> None:
    """Raise PolicyDenied unless policy `name` allows `actor` (for `record`, when given)."""
    fn = _policies.get(name)
    if fn is None:
        raise ConfigurationError(f"Unknown policy {name!r}")
    result = fn(actor, record)
    # A bool is the answer as it is (no awaitable check on every request); anything else as before.
    allowed = result if result is True or result is False else await result if inspect.isawaitable(result) else result
    if not isinstance(allowed, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ConfigurationError(f"Policy {name!r} must return a bool, got {type(allowed).__name__}")
    if not allowed:
        raise PolicyDenied()


def ensure_registered(names: Iterable[str]) -> None:
    """Raise ConfigurationError naming every policy in `names` that is not registered."""
    missing = sorted({name for name in names if name not in _policies})
    if missing:
        raise ConfigurationError(
            f"Unregistered policies: {', '.join(missing)}. "
            "Register each with @bast.policy(\"<name>\") (or run 'panther create:policy <Name>')"
        )


def apply_scopes[M: "Model"](model: type[M], actor: Actor, query: "Query[M]") -> "Query[M]":
    """Narrow `query` for `actor`. System actors bypass scopes; org scoping is applied by the caller."""
    if actor.type == "system":
        return query
    from bast.models.query import Query

    for fn in _scopes.get(model, ()):
        result = fn(actor, query)
        if not isinstance(result, Query):
            raise ConfigurationError(f"A policy scope for {model.__name__} must return a query")
        kept = query._conditions  # pyright: ignore[reportPrivateUsage]
        got = result._conditions  # pyright: ignore[reportPrivateUsage,reportUnknownMemberType,reportUnknownVariableType]
        if len(got) < len(kept) or any(a is not b for a, b in zip(kept, got)):  # pyright: ignore[reportUnknownArgumentType,reportUnknownVariableType]
            raise ConfigurationError(f"A policy scope for {model.__name__} must keep the query's existing conditions")
        query = result  # pyright: ignore[reportUnknownVariableType]
    return query
