"""The Redis (or Valkey) rate-limit store: GCRA in one Lua script, shared by every process.

A TAT lives in Redis as integer microseconds since the epoch, one string key per limit, expiring at the
TAT itself, written together with it in one `SET ... PXAT` (past it the key means the same as no key).
The script reads the server's own `TIME`, never a worker's clock, so every worker agrees however their
clocks drift; that is why this store uses wall time where the memory store uses a monotonic clock.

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

from bast.rate_limits.store import MICROS, Decision, Hit, Lock, StoreUnavailable, micros

# KEYS: one per hit. ARGV: for each hit, its interval then its tolerance, in integer microseconds, then 1 if it
# passes (`refuse="pass"`) or 0. Returns {allowed (1 or 0), retry_after in microseconds, index of the refusing hit
# with the largest wait (0-based, -1 when allowed), raised (1 if any refusing hit does not pass, else 0)}; errors,
# writing nothing, when a TAT would be out of range.
# Numbers are formatted with %.0f: epoch microseconds are far under 2^53, so doubles hold them exactly,
# and `tostring` would render large ones in exponent form.
_HIT: Final = """
local MAX_TAT = 9007199254740991 -- 2^53 - 1: the most a Lua double holds exactly (about 285 years)
local t = redis.call('TIME')
local now = t[1] * 1000000 + t[2]
local pending = {}
local order = {}
local worst = -1
local worst_wait = 0
local raised = 0
for i = 1, #KEYS do
  local key = KEYS[i]
  local interval = tonumber(ARGV[3 * i - 2])
  local tolerance = tonumber(ARGV[3 * i - 1])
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
    if ARGV[3 * i] == '0' then raised = 1 end
    if worst == -1 or wait > worst_wait then
      worst = i - 1
      worst_wait = wait
    end
  end
end
if worst ~= -1 then
  return {0, string.format('%.0f', worst_wait), worst, raised}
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
return {1, '0', -1, 0}
"""

# The lockout counters (`lock_attempt`). KEYS: for each subject its count key, then its lock key. ARGV: for each
# subject its attempts, then its window and duration in whole milliseconds. A count is an integer key
# expiring a window after its first attempt (INCR, then PEXPIRE when it is new: both in this script, so a count
# never outlives its window); a lock is a key whose value is its end in epoch milliseconds, expiring then.
# Returns the wait in milliseconds as a string: "0" when counted and none is locked.
_LOCK_ATTEMPT: Final = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
local n = #KEYS / 2
local wait = 0
for i = 1, n do
  local until_ms = tonumber(redis.call('GET', KEYS[2 * i]))
  if until_ms ~= nil and until_ms - now > wait then wait = until_ms - now end
end
if wait > 0 then return string.format('%.0f', wait) end
local longest = 0
for i = 1, n do
  local attempts = tonumber(ARGV[3 * i - 2])
  local window = tonumber(ARGV[3 * i - 1])
  local duration = tonumber(ARGV[3 * i])
  local count = redis.call('INCR', KEYS[2 * i - 1])
  if count == 1 then redis.call('PEXPIRE', KEYS[2 * i - 1], window) end
  if count > attempts then
    redis.call('SET', KEYS[2 * i], string.format('%.0f', now + duration), 'PX', duration)
    redis.call('DEL', KEYS[2 * i - 1])
    if duration > longest then longest = duration end
  end
end
return string.format('%.0f', longest)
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
        self._lock_sha: str | None = None

    async def hit(self, hits: Sequence[Hit]) -> Decision:
        keys = [f"{self._prefix}{h.key}" for h in hits]
        args: list[int] = []
        for h in hits:
            # At least 1 µs, or a sub-microsecond interval would round to 0 and never refuse.
            args += [max(1, micros(h.interval)), micros(h.tolerance), 1 if h.passes else 0]
        try:
            reply = await self._evalsha(keys, args)
        except (RedisError, OSError) as exc:
            raise StoreUnavailable(str(exc)) from exc
        return _decision(reply, len(hits))

    async def first_refusal(self, key: str, ttl: float) -> bool:
        try:
            created = await self._redis.set(f"{self._prefix}audit:{key}", 1, nx=True, px=max(1, round(ttl * 1000)))
        except (RedisError, OSError) as exc:
            raise StoreUnavailable(str(exc)) from exc
        return bool(created)

    async def lock_attempt(self, locks: Sequence[Lock]) -> float:
        keys: list[str] = []
        args: list[int] = []
        for lock in locks:
            keys += [self._lock_key("count", lock.key), self._lock_key("lock", lock.key)]
            args += [lock.attempts, max(1, round(lock.window * 1000)), max(1, round(lock.duration * 1000))]
        try:
            if self._lock_sha is None:
                self._lock_sha = await self._redis.script_load(_LOCK_ATTEMPT)
            try:
                reply = await self._redis.evalsha(self._lock_sha, len(keys), *keys, *args)
            except NoScriptError:
                self._lock_sha = await self._redis.script_load(_LOCK_ATTEMPT)
                reply = await self._redis.evalsha(self._lock_sha, len(keys), *keys, *args)
        except (RedisError, OSError) as exc:
            raise StoreUnavailable(str(exc)) from exc
        try:
            wait = int(reply)  # pyright: ignore[reportArgumentType]
        except (TypeError, ValueError) as exc:
            raise StoreUnavailable(f"malformed lockout reply: {reply!r}") from exc
        if wait < 0:
            raise StoreUnavailable(f"malformed lockout reply: {reply!r}")
        return wait / 1000

    async def lock_clear(self, keys: Sequence[str], *, unlock: bool) -> None:
        names = [self._lock_key("count", key) for key in keys]
        if unlock:
            names += [self._lock_key("lock", key) for key in keys]
        if not names:
            return
        try:
            await self._redis.delete(*names)
        except (RedisError, OSError) as exc:
            raise StoreUnavailable(str(exc)) from exc

    def _lock_key(self, kind: str, key: str) -> str:
        return f"{self._prefix}lockout:{kind}:{key}"

    async def close(self) -> None:
        await self._redis.aclose(close_connection_pool=True)

    async def _evalsha(self, keys: list[str], args: list[int]) -> object:
        """Run the script by its hash, loading it first (or again after a `SCRIPT FLUSH` or restart)."""
        if self._sha is None:
            self._sha = await self._redis.script_load(_HIT)
        try:
            return await self._redis.evalsha(self._sha, len(keys), *keys, *args)
        except NoScriptError:
            self._sha = await self._redis.script_load(_HIT)
            return await self._redis.evalsha(self._sha, len(keys), *keys, *args)


def _decision(reply: object, count: int) -> Decision:
    """The script's reply for `count` hits as a `Decision`. A reply of any other shape (a proxy in the way, an
    edited script) raises `StoreUnavailable`, so it gets the outage behaviour the limits configure rather
    than a server error."""
    try:
        if not isinstance(reply, list) or len(reply) != 4:  # pyright: ignore[reportUnknownArgumentType]
            raise ValueError("not a list of four")
        values: list[object] = list(reply)  # pyright: ignore[reportUnknownArgumentType]
        allowed, wait, index, raised = (int(value) for value in values)  # pyright: ignore[reportArgumentType, reportCallIssue]
    except (TypeError, ValueError) as exc:
        raise StoreUnavailable(f"malformed rate-limit reply: {reply!r}") from exc
    if allowed == 1:
        return Decision(True, 0.0, None)
    if allowed != 0 or wait < 0 or not 0 <= index < count or raised not in (0, 1):
        raise StoreUnavailable(f"malformed rate-limit reply: {reply!r}")
    return Decision(False, wait / MICROS, index, raised == 1)
