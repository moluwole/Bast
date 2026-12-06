"""The cache runtime the `cache` feature installs (`bast.hooks.Hooks.cache`): the named stores, how keys and
entries are spelled, tag tokens, `remember`'s stampede protection, and an unreachable store answering as a miss.

Keys (after the store's own prefix), see `docs/features/cache.md`:

    o:{org}:k:{key}                      a key in the organization's scope (org `-` for no organization)
    o:{org}:c:{caller}:k:{key}           a key in one caller's scope (caller: a digest of type, id and roles)
    o:{org}:c:{caller}:r:{action}:...    an action's cached result
    g:k:{key}                            a key across organizations
    o:{org}:t:{tag} / g:t:{tag}          a tag's current token, in one organization / across them all
    l:{entry key}                        the stampede lock of an entry being computed

The fixed segments come first and never come from the caller, so no key spells another scope's key.

An entry is `B1` + its header (JSON: the token of each of its tags when it was computed) + newline + the
payload. It is a hit only while every one of those tokens is still the tag's current one: invalidating a
tag gives it a new random token. A counter (`increment`) is stored as bare digits.
"""

import asyncio
import hashlib
import hmac
import logging
import math
import secrets
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, TypeVar

import orjson

from bast._context import Actor
from bast._lazy import is_model_class
from bast.cache.store import MemoryStore, Store, StoreUnavailable
from bast.errors import ConfigurationError

logger = logging.getLogger("bast.cache")

_T = TypeVar("_T")

DEFAULT_MAX_VALUE_BYTES: Final = 1024 * 1024
DEFAULT_LOCK_TIMEOUT: Final = 10.0
MAX_KEY_LENGTH: Final = 512
MAX_TAG_LENGTH: Final = 200
TAG_TTL: Final = 30 * 24 * 3600.0
"""Seconds a tag token is kept. When one expires a new one is made: the entries stamped with the old one
become misses, never stale hits."""
POLL_INTERVAL: Final = 0.05
"""Seconds between looks at an entry another process is computing (`remember` across processes)."""
OUTAGE_LOG_EVERY: Final = 60.0
_MAGIC: Final = b"B1"


@dataclass(frozen=True)
class Where:
    """Which store an operation uses, and the scope its keys live in."""

    store_name: str
    store: Store
    scope: str
    """The key prefix of the scope (`o:1:`, `o:1:c:<digest>:`, `g:`)."""
    org: str | None
    """The organization segment of the scope's tags (`1`, `-`); None across organizations."""


class _LeaderGone(Exception):
    """The coroutine computing an entry stopped without a value: the ones waiting compute it themselves."""


class CacheRuntime:
    def __init__(
        self,
        *,
        stores: Mapping[str, Store],
        default: str,
        max_value_bytes: int = DEFAULT_MAX_VALUE_BYTES,
        lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
        digest_key: bytes | None = None,
    ) -> None:
        if default not in stores:
            raise ConfigurationError(f"The default cache store {default!r} is not defined")
        self.stores = dict(stores)
        self.default = default
        self.max_value_bytes = max_value_bytes
        self.lock_timeout = lock_timeout
        self._digest_key = digest_key
        self._flights: dict[tuple[str, str], asyncio.Future[Any]] = {}
        self._last_outage_log = -math.inf

    def __repr__(self) -> str:
        return f"CacheRuntime(default={self.default!r}, stores={list(self.stores)!r})"

    # --- stores and keys ------------------------------------------------------------------------------

    def store(self, name: str | None) -> tuple[str, Store]:
        key = self.default if name is None else name
        try:
            return key, self.stores[key]
        except KeyError:
            raise ConfigurationError(f"Unknown cache store {key!r} (defined: {', '.join(self.stores)})") from None

    def digest(self, *parts: str) -> str:
        """A digest of `parts` for a key: HMAC-SHA256 under the key derived from APP_KEY (plain SHA-256 without
        one), so what went in cannot be read from the key, nor confirmed by digesting a guess when keyed."""
        data = "\x00".join(parts).encode()
        if self._digest_key is None:
            return hashlib.sha256(data).hexdigest()[:32]
        return hmac.new(self._digest_key, data, hashlib.sha256).hexdigest()[:32]

    def caller_digest(self, actor: Actor) -> str:
        return self.digest("caller", actor.type, actor.id or "", *sorted(actor.roles))

    @staticmethod
    def org_segment(org: int | None) -> str:
        return "-" if org is None else str(org)

    def tag_key(self, org: int | str | None, tag: str, *, across: bool = False) -> str:
        if across:
            return f"g:t:{tag}"
        segment = org if isinstance(org, str) else self.org_segment(org)
        return f"o:{segment}:t:{tag}"

    def tag_keys(self, where: Where, tags: Iterable[Any]) -> list[str]:
        """The token keys an entry in `where` tagged `tags` records: each tag's organization token (none
        across organizations) and its global one."""
        keys: list[str] = []
        for tag in tag_names(tags):
            if where.org is not None:
                keys.append(self.tag_key(where.org, tag))
            keys.append(self.tag_key(None, tag, across=True))
        return keys

    # --- outage ---------------------------------------------------------------------------------------

    def unavailable(self, store_name: str, exc: StoreUnavailable) -> None:
        """Log an unreachable store, at most once a minute (a request stream would log it on every call)."""
        now = time.monotonic()
        if now - self._last_outage_log < OUTAGE_LOG_EVERY:
            return
        self._last_outage_log = now
        logger.warning(
            "The cache store %r could not be reached (%s): reads are misses, writes and invalidations are "
            "skipped (entries live until their TTL) until it answers again",
            store_name,
            exc,
        )

    # --- entries --------------------------------------------------------------------------------------

    @staticmethod
    def encode(tag_keys: Sequence[str], tokens: Sequence[bytes], payload: bytes) -> bytes:
        header = [[key, token.decode()] for key, token in zip(tag_keys, tokens, strict=True)]
        return _MAGIC + orjson.dumps(header) + b"\n" + payload

    @staticmethod
    def split(raw: bytes | None) -> tuple[list[tuple[str, str]], bytes] | None:
        """An entry's (tag key, token) pairs and payload; None for a missing value or anything else."""
        if raw is None or not raw.startswith(_MAGIC):
            return None
        header, newline, payload = raw[len(_MAGIC) :].partition(b"\n")
        if not newline:
            return None
        try:
            pairs: object = orjson.loads(header)
        except orjson.JSONDecodeError:
            return None
        if not isinstance(pairs, list):
            return None
        out: list[tuple[str, str]] = []
        for pair in pairs:  # pyright: ignore[reportUnknownVariableType]
            if not (isinstance(pair, list) and len(pair) == 2 and all(isinstance(p, str) for p in pair)):  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]
                return None
            out.append((pair[0], pair[1]))  # pyright: ignore[reportUnknownArgumentType]
        return out, payload

    @classmethod
    def payload_of(cls, raw: bytes | None, tag_keys: Sequence[str], tag_values: Sequence[bytes | None]) -> bytes | None:
        """The payload of `raw` if it is an entry tagged exactly `tag_keys` whose tokens all still match
        `tag_values` (the tags' current tokens); else None."""
        entry = cls.split(raw)
        if entry is None:
            return None
        pairs, payload = entry
        if [key for key, _ in pairs] != list(tag_keys):
            return None
        for (_, token), current in zip(pairs, tag_values, strict=True):
            if current is None or token.encode() != current:
                return None
        return payload

    async def read(self, where: Where, key: str, tag_keys: Sequence[str]) -> tuple[bytes | None, list[bytes | None]]:
        """The entry's payload (None on a miss) and the current tokens of its tags, in one round trip."""
        values = await where.store.get_many([key, *tag_keys])
        tag_values = values[1:]
        return self.payload_of(values[0], tag_keys, tag_values), tag_values

    async def read_any(self, where: Where, key: str) -> bytes | None:
        """The payload of whatever entry is under `key` if its tags are all still current, reading the tags
        the entry names (a second round trip only for a tagged entry); a counter's digits as they are."""
        raw = (await where.store.get_many([key]))[0]
        entry = self.split(raw)
        if entry is None:
            return raw if raw is not None and _is_counter(raw) else None
        pairs, payload = entry
        if not pairs:
            return payload
        keys = [key for key, _ in pairs]
        return self.payload_of(raw, keys, await where.store.get_many(keys))

    async def tokens(self, where: Where, tag_keys: Sequence[str], known: Sequence[bytes | None]) -> list[bytes]:
        """The current token of each tag, making those that have none (another writer may win the race:
        its token is the one kept)."""
        out: list[bytes] = []
        for key, value in zip(tag_keys, known, strict=True):
            if value is None:
                mine = secrets.token_hex(8).encode()
                existing = await where.store.add(key, mine, ttl=TAG_TTL)
                value = mine if existing is None else existing
            out.append(value)
        return out

    async def write(
        self, where: Where, key: str, payload: bytes, tag_keys: Sequence[str], tokens: Sequence[bytes], ttl: float
    ) -> bool:
        """Store the entry; False when its payload is over the size cap (logged) instead."""
        if len(payload) > self.max_value_bytes:
            logger.warning(
                "A cache value of %d bytes was not cached: CACHE_MAX_VALUE_BYTES is %d",
                len(payload),
                self.max_value_bytes,
            )
            return False
        await where.store.set(key, self.encode(tag_keys, tokens, payload), ttl=ttl)
        return True

    async def invalidate(self, where: Where, tags: Iterable[Any]) -> bool:
        """Give each tag a new token in `where`'s organization (or across organizations); False when the
        store could not be reached (logged)."""
        keys = [self.tag_key(where.org, tag, across=where.org is None) for tag in tag_names(tags)]
        try:
            for key in keys:
                await where.store.set(key, secrets.token_hex(8).encode(), ttl=TAG_TTL)
        except StoreUnavailable as exc:
            self.unavailable(where.store_name, exc)
            return False
        return True

    async def invalidate_written(self, written: Iterable[tuple[str | None, str]]) -> None:
        """Invalidate tags after a commit, on every store: `(organization segment, tag)`, segment None meaning
        across organizations. An unreachable store is logged, never raised: the commit stands."""
        pairs = sorted(set(written), key=lambda pair: (pair[0] is None, pair[0] or "", pair[1]))
        for name, store in self.stores.items():
            try:
                for org, tag in pairs:
                    key = self.tag_key(org, tag, across=org is None)
                    await store.set(key, secrets.token_hex(8).encode(), ttl=TAG_TTL)
            except StoreUnavailable as exc:
                self.unavailable(name, exc)

    # --- remember -------------------------------------------------------------------------------------

    async def remember(
        self,
        where: Where,
        key: str,
        tag_keys: Sequence[str],
        ttl: float,
        produce: Callable[[], Awaitable[tuple[bytes, _T]]],
        decode: Callable[[bytes], _T],
    ) -> _T:
        """The entry's value, or `produce()`'s (payload, value), stored. One coroutine per process computes a
        missing entry while the others wait for it; across processes sharing a store, one holds a lock and
        the others poll until the entry lands or the lock lapses (then compute it themselves)."""
        try:
            payload, known = await self.read(where, key, tag_keys)
        except StoreUnavailable as exc:
            self.unavailable(where.store_name, exc)
            return (await produce())[1]
        if payload is not None:
            return decode(payload)

        flight_key = (where.store_name, key)
        flight = self._flights.get(flight_key)
        if flight is not None:
            try:
                return await asyncio.shield(flight)
            except Exception:
                pass  # the leader failed: compute it here, without waiting on anyone again
            return await self._compute(where, key, tag_keys, known, ttl, produce, decode, lock=False)

        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._flights[flight_key] = future
        try:
            value = await self._compute(where, key, tag_keys, known, ttl, produce, decode, lock=True)
        except BaseException as exc:
            future.set_exception(exc if isinstance(exc, Exception) else _LeaderGone())
            future.exception()  # retrieved: nobody may be waiting
            raise
        else:
            future.set_result(value)
            return value
        finally:
            if self._flights.get(flight_key) is future:
                del self._flights[flight_key]

    async def _compute(
        self,
        where: Where,
        key: str,
        tag_keys: Sequence[str],
        known: Sequence[bytes | None],
        ttl: float,
        produce: Callable[[], Awaitable[tuple[bytes, _T]]],
        decode: Callable[[bytes], _T],
        *,
        lock: bool,
    ) -> _T:
        try:
            # Read before computing: a write committed while this computes bumps a token, and the entry
            # stored below, stamped with the old one, is already a miss.
            tokens = await self.tokens(where, tag_keys, known)
        except StoreUnavailable as exc:
            self.unavailable(where.store_name, exc)
            return (await produce())[1]

        lock_key = f"l:{key}"
        locked = False
        if lock and not isinstance(where.store, MemoryStore):  # one process: the flight above is enough
            try:
                locked = await where.store.add(lock_key, b"1", ttl=self.lock_timeout) is None
                if not locked:
                    found = await self._wait(where, key, tag_keys, lock_key)
                    if found is not None:
                        return decode(found)
            except StoreUnavailable as exc:
                self.unavailable(where.store_name, exc)
        try:
            payload, value = await produce()
            try:
                await self.write(where, key, payload, tag_keys, tokens, ttl)
            except StoreUnavailable as exc:
                self.unavailable(where.store_name, exc)
            return value
        finally:
            if locked:
                try:
                    await where.store.delete([lock_key])
                except StoreUnavailable:
                    pass  # it lapses on its own

    async def _wait(self, where: Where, key: str, tag_keys: Sequence[str], lock_key: str) -> bytes | None:
        """Poll for the entry another process is computing: its payload once it lands, None once the lock is
        gone (or held too long) without one."""
        deadline = time.monotonic() + self.lock_timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(POLL_INTERVAL)
            values = await where.store.get_many([key, lock_key, *tag_keys])
            payload = self.payload_of(values[0], tag_keys, values[2:])
            if payload is not None:
                return payload
            if values[1] is None:
                return None
        return None

    # --- lifetime -------------------------------------------------------------------------------------

    async def clear_all(self) -> None:
        """Empty every store (tests): on Redis, every key under each store's prefix."""
        for name, store in self.stores.items():
            try:
                await store.clear()
            except StoreUnavailable as exc:
                self.unavailable(name, exc)

    async def close(self) -> None:
        for name, store in self.stores.items():
            try:
                await store.close()
            except Exception:
                logger.exception("Could not close the cache store %r", name)


def _is_counter(raw: bytes) -> bool:
    return raw.isdigit() or (raw[:1] == b"-" and raw[1:].isdigit())


def tag_names(tags: Iterable[Any]) -> list[str]:
    """Each tag as its name: a string as it is, a Model as its plural (`orders`). Refuses anything else, an
    empty name, one over MAX_TAG_LENGTH characters, and a lone string (`tags="orders"`, a common slip)."""
    if isinstance(tags, str):
        raise TypeError("tags must be a tuple or list of tags, not a string: write tags=(\"orders\",)")
    names: list[str] = []
    for tag in tags:
        if is_model_class(tag):
            name: object = tag.__bast__.plural
        else:
            name = tag
        if not isinstance(name, str):
            raise TypeError(f"A cache tag is a string or a Model, got {type(tag).__name__}")
        if not name or len(name) > MAX_TAG_LENGTH:
            raise ValueError(f"A cache tag must be 1 to {MAX_TAG_LENGTH} characters")
        names.append(name)
    return names


def check_key(key: object) -> str:
    if not isinstance(key, str):
        raise TypeError(f"A cache key is a string, got {type(key).__name__}")
    if not key or len(key) > MAX_KEY_LENGTH:
        raise ValueError(f"A cache key must be 1 to {MAX_KEY_LENGTH} characters")
    return key


def check_ttl(ttl: object) -> float:
    if isinstance(ttl, bool) or not isinstance(ttl, int | float):
        raise TypeError(f"ttl is a number of seconds, got {type(ttl).__name__}")
    if not (math.isfinite(ttl) and ttl > 0):
        raise ValueError("ttl must be a finite number of seconds above 0")
    return float(ttl)
