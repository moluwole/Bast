"""The cache store protocol and the in-memory store.

A store holds bytes under string keys, each with a time to live. It knows nothing about organizations,
tags or values: `bast.cache.cache` builds the keys and encodes the values. Redis implements the same
protocol (`bast.cache.redis_store`) for deployments with more than one process; the memory store is
exact only within one process, so its invalidations reach no other process.
"""

import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import Final, Protocol

DEFAULT_MAX_ENTRIES: Final = 10_000


class StoreUnavailable(Exception):
    """The backing store could not be reached, timed out or answered nonsense: the cache treats it as a miss."""


class Store(Protocol):
    async def get_many(self, keys: Sequence[str]) -> list[bytes | None]:
        """The value of each key, None for one that is missing or expired, in the order given."""
        ...

    async def set(self, key: str, value: bytes, *, ttl: float) -> None:
        """Store `value` under `key` for `ttl` seconds, replacing what was there."""
        ...

    async def set_many(self, items: Sequence[tuple[str, bytes]], *, ttl: float) -> None:
        """Store each (key, value) for `ttl` seconds (one round trip on Redis)."""
        ...

    async def add(self, key: str, value: bytes, *, ttl: float | None) -> bytes | None:
        """Store `value` only if `key` holds nothing: None when it was stored, else the value already there.
        `ttl` None keeps it until it is deleted (or evicted)."""
        ...

    async def delete(self, keys: Sequence[str]) -> int:
        """Remove the keys; how many were there."""
        ...

    async def delete_if(self, key: str, value: bytes) -> bool:
        """Remove `key` only while it still holds `value`, atomically; whether it did."""
        ...

    async def incr(self, key: str, by: int, *, ttl: float) -> int:
        """Add `by` to the integer under `key` (0 when missing) and return the result, atomically. A counter
        made by this call expires after `ttl` seconds; an existing counter keeps its expiry."""
        ...

    async def clear(self) -> None:
        """Remove every entry this store holds (on Redis: every key under its prefix)."""
        ...

    async def close(self) -> None: ...


class MemoryStore:
    """Process-local store: a dict with expiry times (from a monotonic clock) and a least-recently-used cap.

    No awaits inside an operation, so each is atomic on one event loop."""

    SWEEP_EVERY = 1000

    def __init__(self, *, max_entries: int = DEFAULT_MAX_ENTRIES, clock: Callable[[], float] = time.monotonic) -> None:
        self._max = max_entries
        self._clock = clock
        self._entries: OrderedDict[str, tuple[bytes, float | None]] = OrderedDict()  # key -> (value, expires at)
        self._writes = 0

    def _live(self, key: str, now: float) -> bytes | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        value, expires = entry
        if expires is not None and expires <= now:
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return value

    def _put(self, key: str, value: bytes, expires: float | None) -> None:
        self._entries[key] = (value, expires)
        self._entries.move_to_end(key)
        self._writes += 1
        if self._writes % self.SWEEP_EVERY == 0:
            self._sweep(self._clock())
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)

    async def get_many(self, keys: Sequence[str]) -> list[bytes | None]:
        now = self._clock()
        return [self._live(key, now) for key in keys]

    async def set(self, key: str, value: bytes, *, ttl: float) -> None:
        self._put(key, value, self._clock() + ttl)

    async def set_many(self, items: Sequence[tuple[str, bytes]], *, ttl: float) -> None:
        expires = self._clock() + ttl
        for key, value in items:
            self._put(key, value, expires)

    async def add(self, key: str, value: bytes, *, ttl: float | None) -> bytes | None:
        now = self._clock()
        existing = self._live(key, now)
        if existing is not None:
            return existing
        self._put(key, value, None if ttl is None else now + ttl)
        return None

    async def delete(self, keys: Sequence[str]) -> int:
        now = self._clock()
        removed = 0
        for key in keys:
            if self._live(key, now) is not None:
                del self._entries[key]
                removed += 1
        return removed

    async def delete_if(self, key: str, value: bytes) -> bool:
        if self._live(key, self._clock()) != value:
            return False
        del self._entries[key]
        return True

    async def incr(self, key: str, by: int, *, ttl: float) -> int:
        now = self._clock()
        current = self._live(key, now)
        if current is None:
            total, expires = by, now + ttl
        else:
            try:
                total = int(current) + by
            except ValueError:
                raise TypeError("the cached value is not a counter") from None
            expires = self._entries[key][1]
        self._put(key, str(total).encode(), expires)
        return total

    async def clear(self) -> None:
        self._entries.clear()

    async def close(self) -> None:
        self._entries.clear()

    def _sweep(self, now: float) -> None:
        expired = [key for key, (_, expires) in self._entries.items() if expires is not None and expires <= now]
        for key in expired:
            del self._entries[key]
