"""Named policies (the one permission check every door uses) and per-model list scopes."""

import inspect
from collections.abc import Awaitable, Callable, Generator, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from bast._context import Actor
from bast.errors import ConfigurationError, PolicyDenied, bare_copy

if TYPE_CHECKING:
    from bast.models.base import Model
    from bast.models.query import Query

type PolicyFn = Callable[[Actor, Any | None], bool | Awaitable[bool]]
type ScopeFn = Callable[[Actor, Any], Any]

_policies: dict[str, PolicyFn] = {}
_scopes: dict[type, list[ScopeFn]] = {}
_checked: ContextVar[Actor | None] = ContextVar("bast_policy_actor", default=None)
_tracking = False
"""Whether `check` records the actor it checks (`checked_actor`): only for an app with a credential step that opts
in to `refusal_is_anonymous`, so an app with none pays nothing for it on every request. Set by each app build."""


def track_checked_actors(on: bool) -> None:
    """Framework-internal (`Bast(...)`, from its `credential_steps`): whether `check` records the actor whose policy
    it asks, for `bast.auth.credential_refusal()`. Each build sets it, so an app never inherits an earlier one's."""
    global _tracking
    _tracking = on


def checked_actor() -> Actor | None:
    """Framework-internal (`bast.auth.credential_refusal`): the actor whose policy `check` is asking, while it runs
    (with `track_checked_actors` on; None otherwise)."""
    return _checked.get()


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


_DEFAULTS: dict[str, PolicyFn] = {}
"""Framework-internal policies an app may replace with its own (`register_default`)."""


def register_default(name: str, fn: PolicyFn) -> None:
    """Framework-internal: register `fn` as the default of policy `name`, which an app replaces by registering its
    own (`@bast.policy(name)`). Like a built-in it survives test snapshots: a built-in action whose policy the
    app is meant to write (`ai_limits.set`) gets a default that denies, so the app starts without one and the
    action is refused until the app says who may run it."""
    existing = _DEFAULTS.get(name)
    if existing is not None and existing is not fn:
        raise ConfigurationError(f"Default policy {name!r} is already registered")
    if name in _BUILTINS:
        raise ConfigurationError(f"Policy {name!r} is already registered")
    _DEFAULTS[name] = fn
    _policies.setdefault(name, fn)  # an app's own policy, registered first, stays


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
        for name, fn in _DEFAULTS.items():
            _policies.setdefault(name, fn)
        _scopes.clear()
        _scopes.update(saved_scopes)


def policy[F: PolicyFn](name: str) -> Callable[[F], F]:
    """Register `fn(actor, record) -> bool` (sync or async) under `name`; it replaces a framework default.

    A policy refuses by returning False (`PolicyDenied`, `forbidden`), or by raising a `PolicyDenied` subclass of
    the app's, which answers with its own code, message and 4xx status (`class EmailNotVerified(PolicyDenied)`,
    code `EMAIL_NOT_VERIFIED`, 403); either is audited as denied. Anything else it raises propagates as an error.
    """

    def decorator(fn: F) -> F:
        if name in _policies and _policies[name] is not _DEFAULTS.get(name):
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
    """Raise PolicyDenied unless policy `name` allows `actor` (for `record`, when given).

    A policy returning False raises a plain `PolicyDenied`, or for an anonymous actor that carries a refused
    credential (`Actor.credential_refusal`, from a credential step with `refusal_is_anonymous`) a copy of that
    refusal, as the request would have been answered had the step not opted in. One that raises a `PolicyDenied`
    subclass of the app's (its own code, message and 4xx status) has it propagate as it is, audited as denied either
    way. Any other exception the policy raises propagates as an error."""
    fn = _policies.get(name)
    if fn is None:
        raise ConfigurationError(f"Unknown policy {name!r}")
    token = _checked.set(actor) if _tracking else None
    try:
        result = fn(actor, record)
        # A bool is the answer as it is (no awaitable check on every request); anything else as before.
        allowed = result if result is True or result is False else await result if inspect.isawaitable(result) else result
    finally:
        if token is not None:
            _checked.reset(token)
    if not isinstance(allowed, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ConfigurationError(f"Policy {name!r} must return a bool, got {type(allowed).__name__}")
    if not allowed:
        refusal = actor.credential_refusal if actor.type == "anonymous" else None
        if refusal is not None:
            raise bare_copy(refusal)  # a fresh exception each time: one request may answer it from several fields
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
