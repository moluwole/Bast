"""The Redis (or Valkey) rate-limit store: GCRA in one Lua script, shared by every process.

A TAT lives in Redis as integer microseconds since the epoch, one string key per limit, expiring at the
TAT itself, written together with it in one `SET ... PXAT` (past it the key means the same as no key). The script reads the server's own `TIME`, never
a worker's clock, so every worker agrees however their clocks drift; that is why this store uses wall
time where the memory store uses a monotonic clock.

The whole batch is one script, so it is atomic: every hit passes and every TAT advances, or nothing is
written. A key repeated within a batch sees its own earlier charge, as in the memory store. The script
uses only commands Redis 7 and Valkey 7/8 share, and touches only the keys it is given.

Any Redis error, timeout or connection failure surfaces as `StoreUnavailable`; the limiter decides
whether that fails open or closed.
"""

from collections.abc import Sequence
from typing import Final

import redis.asyncio as aioredis
from redis.exceptions import NoScriptError, RedisError

from bast.rate_limits.store import Decision, Hit, StoreUnavailable

_MICROS: Final = 1_000_000

# KEYS: one per hit. ARGV: for each hit, its interval then its tolerance, in integer microseconds.
# Returns {allowed (1 or 0), retry_after in microseconds, index of the refusing hit with the largest
# wait (0-based, -1 when allowed)}; errors, writing nothing, when a TAT would be out of range. Numbers are formatted with %.0f: epoch microseconds are far under
# 2^53, so doubles hold them exactly, and `tostring` would render large ones in exponent form.
_HIT: Final = """
local MAX_TAT = 9007199254740991 -- 2^53 - 1: the most a Lua double holds exactly (about 285 years)
local t = redis.call('TIME')
local now = t[1] * 1000000 + t[2]
local pending = {}
local order = {}
local worst = -1
local worst_wait = 0
for i = 1, #KEYS do
  local key = KEYS[i]
  local interval = tonumber(ARGV[2 * i - 1])
  local tolerance = tonumber(ARGV[2 * i])
  local tat = pending[key]
  if tat == nil then
    tat = tonumber(redis.call('GET', key))
  end
  local base = now
  if tat ~= nil and tat > now then base = tat end
  if base - now <= tolerance then
    if pending[key] == nil then order[#order + 1] = key end
    pending[key] = base + interval
  else
    local wait = tat - tolerance - now
    if worst == -1 or wait > worst_wait then
      worst = i - 1
      worst_wait = wait
    end
  end
end
if worst ~= -1 then
  return {0, string.format('%.0f', worst_wait), worst}
end
-- Check every TAT before writing any: a Redis error midway is not rolled back, so a key written
-- without its expiry would lock its limit out for good.
for _, key in ipairs(order) do
  if pending[key] > MAX_TAT then
    return redis.error_reply('rate limit interval out of range')
  end
end
for _, key in ipairs(order) do
  redis.call('SET', key, string.format('%.0f', pending[key]), 'PXAT', string.format('%.0f', math.ceil(pending[key] / 1000)))
end
return {1, '0', -1}
"""


class RedisStore:
    """Rate-limit store on Redis or Valkey. Needs the `Bast[rate-limits]` extra (the redis client)."""

    def __init__(self, url: str, *, prefix: str = "bast:rl:", timeout: float = 0.5) -> None:
        self._prefix = prefix
        # Short timeouts: a limiter sits on the request path, so a slow Redis must fail fast.
        self._redis: aioredis.Redis = aioredis.from_url(
            url,
            decode_responses=True,
            socket_timeout=timeout,
            socket_connect_timeout=timeout,
        )
        self._sha: str | None = None

    async def hit(self, hits: Sequence[Hit]) -> Decision:
        keys = [f"{self._prefix}{h.key}" for h in hits]
        args: list[int] = []
        for h in hits:
            # At least 1 µs, or a sub-microsecond interval would round to 0 and never refuse.
            args += [max(1, round(h.interval * _MICROS)), round(h.tolerance * _MICROS)]
        try:
            reply = await self._evalsha(keys, args)
        except (RedisError, OSError) as exc:
            raise StoreUnavailable(str(exc)) from exc
        allowed, wait, index = reply
        if int(allowed):
            return Decision(True, 0.0, None)
        return Decision(False, int(wait) / _MICROS, int(index))

    async def first_refusal(self, key: str, ttl: float) -> bool:
        try:
            created = await self._redis.set(f"{self._prefix}audit:{key}", 1, nx=True, px=max(1, round(ttl * 1000)))
        except (RedisError, OSError) as exc:
            raise StoreUnavailable(str(exc)) from exc
        return bool(created)

    async def close(self) -> None:
        await self._redis.aclose(close_connection_pool=True)

    async def _evalsha(self, keys: list[str], args: list[int]) -> list[str | int]:
        """Run the script by its hash, loading it first (or again after a `SCRIPT FLUSH` or restart)."""
        if self._sha is None:
            self._sha = await self._redis.script_load(_HIT)
        try:
            return await self._redis.evalsha(self._sha, len(keys), *keys, *args)
        except NoScriptError:
            self._sha = await self._redis.script_load(_HIT)
            return await self._redis.evalsha(self._sha, len(keys), *keys, *args)
