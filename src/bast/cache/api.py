"""`bast.cache.cache`: get, set with a TTL, delete, `remember`, `increment` and `invalidate`, async throughout.

Keys are scoped for you. Inside a context the scope is the context's organization; `for_caller()` narrows it
to the caller (actor type, id and roles); `across_organizations()` shares an entry between every
organization, and is the only scope that works outside a context: grep for it in review. `store(name)` picks
a named store (`config/cache.py`). Views compose: `cache.store("local").for_caller()`.

Values are JSON: a value goes through `bast.serialization.stored_jsonable`, so a Model is stored as its output
model (never a hidden field) and comes back as a dict, a Decimal as its `str`, a tuple as a list. A secret
(SecretStr, SecretBytes) is refused with TypeError, never stored. What `get` and `remember` return is that
JSON form, on a miss as on a hit.

A store in trouble (unreachable, or answering with an error) is a miss: `get` answers None, `set`, `delete`
and `invalidate` False, `increment` None, `remember` computes. It is logged at most once a minute; an
invalidation the store did not take is logged at error, apart, since its entries are served until their TTL.
"""

import inspect
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, Literal


from bast import _json
from bast._context import current_context
from bast.cache.runtime import CacheRuntime, Where, check_key, check_ttl
from bast.cache.store import StoreUnavailable
from bast.errors import ConfigurationError
from bast.serialization import stored_jsonable

type Scope = Literal["organization", "caller", "across"]


def _runtime() -> CacheRuntime:
    from bast.hooks import get_hooks

    runtime = get_hooks().cache
    if runtime is None:
        raise ConfigurationError("The cache needs the 'cache' feature: add it to features in config/app.py")
    return runtime


def encode_value(value: object) -> tuple[bytes, Any]:
    """`value`'s JSON form and its bytes (TypeError for a value JSON cannot hold, a secret included). Stored state:
    a `Decimal` keeps `str`'s spelling (`stored_jsonable`), never a door's."""
    plain = stored_jsonable(value)
    return _json.dumps(plain), plain


class Cache:
    """A view of the cache: a scope and a store. `bast.cache.cache` is the organization's scope on the
    default store; each method below returns a new view."""

    __slots__ = ("_scope", "_store")

    def __init__(self, *, scope: Scope = "organization", store: str | None = None) -> None:
        self._scope: Scope = scope
        self._store = store

    def __repr__(self) -> str:
        return f"Cache(scope={self._scope!r}, store={self._store!r})"

    def for_caller(self) -> "Cache":
        """The same store, scoped to the current caller: their organization, actor and roles."""
        if self._scope == "across":
            raise ConfigurationError("A cache across organizations cannot also be per caller")
        return Cache(scope="caller", store=self._store)

    def across_organizations(self) -> "Cache":
        """The same store, shared by every organization. Only for data that belongs to no organization."""
        if self._scope == "caller":
            raise ConfigurationError("A per-caller cache cannot also be across organizations")
        return Cache(scope="across", store=self._store)

    def store(self, name: str) -> "Cache":
        """The same scope on the store `name` (a store defined in config/cache.py)."""
        return Cache(scope=self._scope, store=name)

    def _where(self, runtime: CacheRuntime) -> Where:
        name, store = runtime.store(self._store)
        if self._scope == "across":
            return Where(name, store, "g:", None)
        ctx = current_context()  # MissingContextError outside one
        org = runtime.org_segment(ctx.organization_id)
        if self._scope == "caller":
            return Where(name, store, f"o:{org}:c:{runtime.caller_digest(ctx.actor)}:", org)
        return Where(name, store, f"o:{org}:", org)

    async def get(self, key: str) -> Any:
        """The value under `key`, or None (missing, expired, invalidated, or the store unreachable)."""
        runtime = _runtime()
        where = self._where(runtime)
        full = f"{where.scope}k:{check_key(key)}"
        try:
            payload = await runtime.read_any(where, full)
        except StoreUnavailable as exc:
            runtime.unavailable(where.store_name, exc)
            return None
        return None if payload is None else _json.loads(payload)

    async def set(self, key: str, value: object, *, ttl: float, tags: Iterable[Any] = ()) -> bool:
        """Store `value` under `key` for `ttl` seconds; True when stored (False: over the size cap, or the store
        unreachable). With `tags` (strings or Models), invalidating any of them drops it.

        The tags are stamped as they are when `set` runs: a write committed while you computed `value` is not
        seen, and the value is served until its TTL. For a value computed from tagged data, use `remember`,
        which reads the tags before it computes."""
        runtime = _runtime()
        where = self._where(runtime)
        full = f"{where.scope}k:{check_key(key)}"
        seconds = check_ttl(ttl)
        tag_keys = runtime.tag_keys(where, tags)
        payload, _ = encode_value(value)
        try:
            tokens = await runtime.tokens(where, tag_keys, [None] * len(tag_keys))
            return await runtime.write(where, full, payload, tag_keys, tokens, seconds)
        except StoreUnavailable as exc:
            runtime.unavailable(where.store_name, exc)
            return False

    async def delete(self, key: str) -> bool:
        """Remove `key`; True if it was there (False when the store is unreachable)."""
        runtime = _runtime()
        where = self._where(runtime)
        full = f"{where.scope}k:{check_key(key)}"
        try:
            return await where.store.delete([full]) > 0
        except StoreUnavailable as exc:
            runtime.unavailable(where.store_name, exc)
            return False

    async def remember(
        self,
        key: str,
        compute: Callable[[], Awaitable[Any] | Any],
        *,
        ttl: float,
        tags: Iterable[Any] = (),
    ) -> Any:
        """The value under `key`, or `compute()`'s, stored for `ttl` seconds. While one caller computes a missing
        value the others wait for it (in this process; across processes on Redis, through a lock). Returns
        the JSON form, as `get` would."""
        runtime = _runtime()
        where = self._where(runtime)
        full = f"{where.scope}k:{check_key(key)}"
        seconds = check_ttl(ttl)
        tag_keys = runtime.tag_keys(where, tags)

        async def produce() -> tuple[bytes, Any]:
            result = compute()
            if inspect.isawaitable(result):
                result = await result
            return encode_value(result)

        return await runtime.remember(where, full, tag_keys, seconds, produce, _json.loads)

    async def increment(self, key: str, by: int = 1, *, ttl: float) -> int | None:
        """Add `by` to the counter under `key` atomically and return it (a new counter starts at 0 and expires
        after `ttl` seconds). None when the store is unreachable; TypeError if `key` holds another value."""
        runtime = _runtime()
        where = self._where(runtime)
        full = f"{where.scope}k:{check_key(key)}"
        seconds = check_ttl(ttl)
        if isinstance(by, bool) or not isinstance(by, int):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("by must be an int")
        try:
            return await where.store.incr(full, by, ttl=seconds)
        except StoreUnavailable as exc:
            runtime.unavailable(where.store_name, exc)
            return None

    async def invalidate(self, *tags: Any) -> bool:
        """Drop every entry tagged with any of `tags` in this organization (across organizations: in every
        organization). False when the store is unreachable."""
        runtime = _runtime()
        return await runtime.invalidate(self._where(runtime), tags)


cache = Cache()
"""The cache, in the current organization's scope, on the default store."""
