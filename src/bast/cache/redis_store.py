"""The Redis (or Valkey) cache store, shared by every process. Needs the redis client (`Bast[cache]`).

Every operation is one round trip. Keys are the store's prefix plus the key given. Any Redis error surfaces as
`StoreUnavailable`: a timeout or connection failure, and an error reply too (a read-only replica after a
failover, `maxmemory` reached, a command the ACL denies), since a cache in trouble is a miss. The one
exception is `incr` on a value that is not a counter: TypeError, the caller's mistake. For `retry_after`
seconds after a timeout or connection failure the store refuses at once without trying Redis: a Redis that
hangs costs one timeout, not one per request.
Uses only commands Redis 7 and Valkey 7/8 share (`SET ... NX GET` needs 7).
"""

import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Final, TypeVar

import redis.asyncio as aioredis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import NoScriptError, RedisError, ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError

from bast.cache.store import StoreUnavailable

_T = TypeVar("_T")

# KEYS[1]: the counter. ARGV: the increment, then the time to live in ms for a counter this call makes.
_INCR: Final = """
local total = redis.call('INCRBY', KEYS[1], ARGV[1])
if redis.call('PTTL', KEYS[1]) == -1 then
  redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
return total
"""

# KEYS[1]: the key. ARGV[1]: the value it must still hold to be deleted.
_DELETE_IF: Final = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""

_NOT_A_COUNTER: Final = ("WRONGTYPE", "not an integer")

_GLOB_SPECIAL: Final = str.maketrans({c: f"\\{c}" for c in "*?[]\\"})


def _ms(seconds: float) -> int:
    return max(1, round(seconds * 1000))


class RedisStore:
    def __init__(
        self,
        url: str,
        *,
        prefix: str = "bast:cache:",
        timeout: float = 0.25,
        retry_after: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._prefix = prefix
        self._retry_after = retry_after
        self._clock = clock
        self._down_until = 0.0
        # Short timeouts: the cache sits on the request path, and a miss is always an acceptable answer.
        self._redis: aioredis.Redis = aioredis.from_url(
            url, decode_responses=False, socket_timeout=timeout, socket_connect_timeout=timeout
        )
        self._incr_sha: str | None = None

    async def _call(self, operation: Callable[[], Awaitable[_T]]) -> _T:
        if self._clock() < self._down_until:
            raise StoreUnavailable("the cache store failed moments ago; not retried yet")
        try:
            return await operation()
        # Chained on purpose: redis-py's errors hold the host and port and the server's reply, never a command's
        # keys or values (the cache keys and entries).
        except (RedisConnectionError, RedisTimeoutError, OSError, TimeoutError) as exc:
            self._down_until = self._clock() + self._retry_after  # unreachable: do not try again at once
            raise StoreUnavailable(type(exc).__name__) from exc
        except RedisError as exc:  # an error reply (read only, out of memory, no permission) or a bad argument
            raise StoreUnavailable(type(exc).__name__) from exc

    def _key(self, key: str) -> str:
        return f"{self._prefix}{key}"

    async def get_many(self, keys: Sequence[str]) -> list[bytes | None]:
        full = [self._key(key) for key in keys]
        values = await self._call(lambda: self._redis.mget(full))
        return [value if isinstance(value, bytes) else None for value in values]  # pyright: ignore[reportUnknownVariableType]

    async def set(self, key: str, value: bytes, *, ttl: float) -> None:
        await self._call(lambda: self._redis.set(self._key(key), value, px=_ms(ttl)))

    async def set_many(self, items: Sequence[tuple[str, bytes]], *, ttl: float) -> None:
        if not items:
            return
        px = _ms(ttl)

        async def run() -> None:
            pipe = self._redis.pipeline(transaction=False)
            for key, value in items:
                pipe.set(self._key(key), value, px=px)  # pyright: ignore[reportUnusedCallResult]
            await pipe.execute()

        await self._call(run)

    async def add(self, key: str, value: bytes, *, ttl: float | None) -> bytes | None:
        full = self._key(key)
        px = None if ttl is None else _ms(ttl)
        old = await self._call(lambda: self._redis.set(full, value, nx=True, get=True, px=px))
        return old if isinstance(old, bytes) else None

    async def delete(self, keys: Sequence[str]) -> int:
        if not keys:
            return 0
        full = [self._key(key) for key in keys]
        return int(await self._call(lambda: self._redis.delete(*full)))

    async def delete_if(self, key: str, value: bytes) -> bool:
        full = self._key(key)
        deleted = await self._call(lambda: self._redis.eval(_DELETE_IF, 1, full, value))  # pyright: ignore[reportUnknownMemberType, reportUnknownLambdaType, reportUnknownArgumentType]
        return deleted == 1

    async def incr(self, key: str, by: int, *, ttl: float) -> int:
        full = self._key(key)
        not_a_counter = object()

        async def run() -> object:
            try:
                return await self._eval_incr(full, by, _ms(ttl))
            except ResponseError as exc:
                if any(marker in str(exc) for marker in _NOT_A_COUNTER):
                    return not_a_counter
                raise

        total = await self._call(run)
        if total is not_a_counter:
            raise TypeError("the cached value is not a counter")
        if not isinstance(total, int):
            raise StoreUnavailable(f"malformed increment reply: {type(total).__name__}")
        return total

    async def _eval_incr(self, key: str, by: int, ttl_ms: int) -> object:
        if self._incr_sha is None:
            self._incr_sha = await self._redis.script_load(_INCR)
        try:
            return await self._redis.evalsha(self._incr_sha, 1, key, by, ttl_ms)  # pyright: ignore[reportUnknownMemberType]
        except NoScriptError:
            self._incr_sha = await self._redis.script_load(_INCR)
            return await self._redis.evalsha(self._incr_sha, 1, key, by, ttl_ms)  # pyright: ignore[reportUnknownMemberType]

    async def clear(self) -> None:
        pattern = self._prefix.translate(_GLOB_SPECIAL) + "*"

        async def run() -> None:
            batch: list[bytes] = []
            async for key in self._redis.scan_iter(match=pattern, count=500):  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
                batch.append(key)  # pyright: ignore[reportUnknownArgumentType]
                if len(batch) >= 500:
                    await self._redis.unlink(*batch)
                    batch.clear()
            if batch:
                await self._redis.unlink(*batch)

        await self._call(run)

    async def close(self) -> None:
        await self._redis.aclose(close_connection_pool=True)
