"""The Redis queue (`QUEUE_DRIVER=redis`, the default): shared by every process of the app, on Redis 7
or Valkey 7/8. Needs the `Bast[jobs]` extra.

Keys (under `prefix`, "bast:jobs:" by default):

- `q:{queue}`: a list of the ids of a queue's jobs that are due;
- `delayed`: a sorted set of the ids of jobs not yet due, scored by `not_before`;
- `inflight`: a sorted set of the ids of reserved jobs, scored by the deadline after which a job
  that was not acknowledged, retried or parked is delivered again (its `timeout` plus
  `job_visibility_margin`): at-least-once delivery, whatever happens to the worker;
- `job:{id}`: a hash of one job: its envelope (`envelope`, the signed JSON as it was pushed,
  rewritten only to re-sign it: by `replace_envelope`, or by a worker's `retry` or trusted `park`
  of an envelope it re-signed with the current key), its delivery state beside it (`attempt`,
  `not_before`, which the signature does not cover, and `delivery`, counted up on every take and
  never reset), what routing needs (`queue`, `timeout`), its status (`status`, `status_expires`),
  and, while it is parked, its parked status (`parked`);
- `parked`: a sorted set of the ids of parked jobs, scored by when they were parked;
- `claim:{key}`: a claim (`SET NX PX`), expiring on the server's clock.

Every change that touches more than one key is one Lua script, so it is atomic: above all, moving
the due delayed jobs and the expired in-flight ones back to their queues, then taking the next job
and marking it in flight, is a single script, so two workers never take the same job. `reserve`
polls that script (every `poll_interval` seconds, until `wait` is over) rather than blocking in
`BLMPOP`: a blocking pop could not mark the job in flight in the same step (a worker dying between
the two would lose it), and would not see delayed jobs fall due while it waits. Scripts use only
commands Redis 7 and Valkey 7/8 both have, and build the per-job and per-queue key names
themselves, so they need a single Redis (or Valkey) server, not a cluster.

Re-signing (`replace_envelope`) is one script too: it compares the stored `envelope` field with the
exact text the caller read and checks the job is not in flight, so a worker taking the job in
between wins and nothing is rewritten. A job whose hash holds an envelope and is not in flight is
waiting (in its queue's list or `delayed`) or parked: every script that moves a job keeps it so.

Statuses: a finished status expires after `status_retention` seconds (the job's hash gets that
expiry; the driver's `clock` decides it as well, so a test clock sees it expire). A parked job's hash
does not expire, so it can always be queued again, but its status still stops being readable
after the retention, as with the memory driver.

Settling is fenced on the delivery (see `bast.jobs.drivers`): the ack, retry and park scripts
change anything only while the job is in flight and the caller's `envelope.delivery` is the one
last given out, and write the finished status in the same step; status writes during a run
(`update_status`: the running state, progress) are fenced the same way. An unfenced `set_status`
never turns a finished status back into an unfinished one, nor takes its expiry away.

Clocks: in-flight deadlines and due times are taken from each worker's own clock, so the hosts
running workers must keep their clock skew well under `job_visibility_margin`, or a job may be
delivered again while it is still running. A job whose worker cannot reach Redis before it starts
(its status write fails) is delivered again after its deadline with `attempt` one higher: a Redis
outage at that moment can use up one of its retries.

An entry that is not an envelope at all (not JSON, the wrong shape, or stored under another job's
id) never stops the queue: it is parked as "failed" with error "EnvelopeRejected", like an
envelope whose signature is wrong, and `reserve` goes on to the next job.
"""

import asyncio
import json
import math
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, replace
from typing import Any, Final, Literal, cast

import redis.asyncio as aioredis
from redis.commands.core import AsyncScript

from bast.actors import ActorRef
from bast.jobs.drivers import Stored, check_replacement, same_seal
from bast.jobs.envelope import FINISHED, REJECTED, Envelope, JobStatus

SOCKET_TIMEOUT: Final = 5.0
"""Seconds to connect, and to wait for any one reply."""
HEALTH_CHECK_INTERVAL: Final = 30
"""Seconds a connection may sit idle before it is checked when next used."""

_PROMOTE_LIMIT: Final = 1000
"""At most this many delayed, and as many expired in-flight, jobs are moved back per reserve."""

# KEYS: delayed, inflight. ARGV: prefix, now, visibility margin, queue names (earliest first).
# Returns {id, envelope, attempt, not_before, queue, delivery, corrupt}, or false when no queue has a
# due job. `corrupt` is '1' when the job's stored delivery counter was unusable (not a whole number
# in 0 .. 2^53, say after tampering): it is reset, and the driver parks the job instead of running
# it. Counters are read with `tonumber` and written with `%%d`, never HINCRBY (which raises on
# non-integers and at int64 max, so one bad job would block every reserve) or `tostring` (which
# renders 1e14 and up in exponent form).
_TAKE: Final = """
local function whole(raw)
  local n = raw and tonumber(raw)
  if not n or n ~= n or n < 0 or n >= 9007199254740992 or n ~= math.floor(n) then return nil end
  return n
end
local prefix, now, margin = ARGV[1], tonumber(ARGV[2]), tonumber(ARGV[3])
local due = redis.call('ZRANGE', KEYS[1], '-inf', ARGV[2], 'BYSCORE', 'LIMIT', 0, %(limit)d)
for _, id in ipairs(due) do
  redis.call('ZREM', KEYS[1], id)
  local queue = redis.call('HGET', prefix .. 'job:' .. id, 'queue')
  if queue then redis.call('RPUSH', prefix .. 'q:' .. queue, id) end
end
local expired = redis.call('ZRANGE', KEYS[2], '-inf', ARGV[2], 'BYSCORE', 'LIMIT', 0, %(limit)d)
for _, id in ipairs(expired) do
  redis.call('ZREM', KEYS[2], id)
  local key = prefix .. 'job:' .. id
  local queue = redis.call('HGET', key, 'queue')
  if queue then
    -- A corrupt attempt is left as it is: the driver rejects the entry when it is taken.
    local attempt = whole(redis.call('HGET', key, 'attempt'))
    if attempt then redis.call('HSET', key, 'attempt', string.format('%%d', attempt + 1)) end
    redis.call('RPUSH', prefix .. 'q:' .. queue, id)
  end
end
for i = 4, #ARGV do
  local list = prefix .. 'q:' .. ARGV[i]
  while true do
    local id = redis.call('LPOP', list)
    if not id then break end
    local job = redis.call('HMGET', prefix .. 'job:' .. id, 'envelope', 'timeout', 'attempt', 'not_before')
    -- An id whose job is gone, or one already in flight (queued twice), is dropped.
    if job[1] and not redis.call('ZSCORE', KEYS[2], id) then
      local deadline = now + (tonumber(job[2]) or 0) + margin
      redis.call('ZADD', KEYS[2], string.format('%%.6f', deadline), id)
      local key = prefix .. 'job:' .. id
      local raw = redis.call('HGET', key, 'delivery')
      local previous = whole(raw)
      local delivery = string.format('%%d', (previous or 0) + 1)
      redis.call('HSET', key, 'delivery', delivery)
      return {id, job[1], job[3] or '0', job[4] or ARGV[2], ARGV[i], delivery, (raw and not previous) and '1' or '0'}
    end
  end
end
return false
""" % {"limit": _PROMOTE_LIMIT}

# Lua helpers the settling scripts share. `current`: whether the caller holds the job's current
# delivery (in flight, and its `delivery` the last one given out). `write_status`: store a status
# ('' for none), with its expiry time ('' while unfinished) and, unless the job is parked, the
# hash's expiry (ms).
_HELPERS: Final = """
local function current(job, inflight, id, delivery)
  return redis.call('ZSCORE', inflight, id) and redis.call('HGET', job, 'delivery') == delivery
end
local function write_status(job, status, expires, pexpire)
  if status == '' then return end
  if expires == '' then
    redis.call('HSET', job, 'status', status)
    redis.call('HDEL', job, 'status_expires')
    redis.call('PERSIST', job)
  else
    redis.call('HSET', job, 'status', status, 'status_expires', expires)
    if redis.call('HEXISTS', job, 'parked') == 0 then redis.call('PEXPIRE', job, pexpire) end
  end
end
-- Store the envelope a worker settles (it verified it) only if its signature differs from the
-- stored one's, as when it re-signed it with the current key: otherwise the stored JSON stays
-- exactly as it was pushed (its delivery state is kept beside it, in the hash).
local function store_settled(job, envelope)
  local stored = redis.call('HGET', job, 'envelope')
  if stored then
    local readable, old = pcall(cjson.decode, stored)
    if readable and type(old) == 'table' and old['signature'] == cjson.decode(envelope)['signature'] then
      return
    end
  end
  redis.call('HSET', job, 'envelope', envelope)
end
"""

# KEYS: job, inflight, delayed, queue list. ARGV: id, envelope, queue, timeout, attempt,
# not_before, now, then "push" (store this envelope, unless the job exists: waiting, in flight,
# parked, or finished with its status kept) or "retry" (fenced on ARGV[9], the delivery being
# retried; stores this envelope only if the worker re-signed it, see `store_settled`), then status, its expiry time, its expiry in ms.
# Returns 1, or 0 if a push found the job existing or a retry no longer holds the delivery
# (nothing changed).
_ENQUEUE: Final = _HELPERS + """
if ARGV[8] == 'push' then
  if redis.call('HEXISTS', KEYS[1], 'envelope') == 1 or redis.call('HEXISTS', KEYS[1], 'status_expires') == 1 then
    return 0
  end
  redis.call('HSET', KEYS[1], 'envelope', ARGV[2])
else
  if not current(KEYS[1], KEYS[2], ARGV[1], ARGV[9]) then return 0 end
  redis.call('ZREM', KEYS[2], ARGV[1])
  store_settled(KEYS[1], ARGV[2])
end
redis.call('HSET', KEYS[1], 'queue', ARGV[3], 'timeout', ARGV[4], 'attempt', ARGV[5], 'not_before', ARGV[6])
redis.call('PERSIST', KEYS[1])
write_status(KEYS[1], ARGV[10], ARGV[11], ARGV[12])
if tonumber(ARGV[6]) <= tonumber(ARGV[7]) then
  redis.call('RPUSH', KEYS[4], ARGV[1])
else
  redis.call('ZADD', KEYS[3], ARGV[6], ARGV[1])
end
return 1
"""

# KEYS: job, inflight. ARGV: id, delivery, status, its expiry time, its expiry in ms. Returns 1, or 0
# if the caller no longer holds the delivery (nothing changed).
_ACK: Final = _HELPERS + """
if not current(KEYS[1], KEYS[2], ARGV[1], ARGV[2]) then return 0 end
redis.call('ZREM', KEYS[2], ARGV[1])
redis.call('HDEL', KEYS[1], 'envelope', 'queue', 'timeout', 'attempt', 'not_before')
write_status(KEYS[1], ARGV[3], ARGV[4], ARGV[5])
if redis.call('HEXISTS', KEYS[1], 'status') == 0 then redis.call('DEL', KEYS[1]) end
return 1
"""

# KEYS: job, inflight, parked. ARGV: id, the delivery held, parked status, status ('' for none),
# its expiry time, parked at, then envelope, queue, timeout and not_before ('' for an entry that
# is not an envelope: what is stored is kept), then '1' if the envelope is trusted (stored if the
# worker re-signed it, see `store_settled`) or '0' (the stored one is kept as it was pushed). Returns 1, or 0 if the caller no longer holds the delivery
# (nothing changed).
_PARK: Final = _HELPERS + """
if not current(KEYS[1], KEYS[2], ARGV[1], ARGV[2]) then return 0 end
redis.call('ZREM', KEYS[2], ARGV[1])
if ARGV[7] ~= '' then
  if ARGV[11] == '1' then
    store_settled(KEYS[1], ARGV[7])
  else
    -- Untrusted: the envelope as it was pushed is kept; this one is stored only if none is.
    redis.call('HSETNX', KEYS[1], 'envelope', ARGV[7])
  end
  redis.call('HSETNX', KEYS[1], 'queue', ARGV[8])
  redis.call('HSETNX', KEYS[1], 'timeout', ARGV[9])
  redis.call('HSET', KEYS[1], 'not_before', ARGV[10])
end
redis.call('HSET', KEYS[1], 'parked', ARGV[3])
write_status(KEYS[1], ARGV[4], ARGV[5], '0')
redis.call('PERSIST', KEYS[1])
redis.call('ZADD', KEYS[3], ARGV[6], ARGV[1])
return 1
"""

# KEYS: job. ARGV: status, its expiry time ('' while unfinished), its expiry in ms. An unfinished
# status never replaces a finished one. Returns 1 if stored.
_SET_STATUS: Final = _HELPERS + """
if ARGV[2] == '' and redis.call('HEXISTS', KEYS[1], 'status_expires') == 1 then return 0 end
write_status(KEYS[1], ARGV[1], ARGV[2], ARGV[3])
return 1
"""

# KEYS: job, inflight. ARGV: id, delivery, status, its expiry time, its expiry in ms. Returns 1, or
# 0 if the caller no longer holds the delivery (nothing changed).
_UPDATE_STATUS: Final = _HELPERS + """
if not current(KEYS[1], KEYS[2], ARGV[1], ARGV[2]) then return 0 end
write_status(KEYS[1], ARGV[3], ARGV[4], ARGV[5])
return 1
"""

# KEYS: job, parked. ARGV: id, prefix, now, status ('' to leave it). Returns 1 if requeued.
_REQUEUE: Final = """
if redis.call('ZREM', KEYS[2], ARGV[1]) == 0 then return 0 end
redis.call('HDEL', KEYS[1], 'parked')
local queue = redis.call('HGET', KEYS[1], 'queue')
if not queue or redis.call('HEXISTS', KEYS[1], 'envelope') == 0 then return 0 end
redis.call('HSET', KEYS[1], 'attempt', '0', 'not_before', ARGV[3])
if ARGV[4] ~= '' and redis.call('HEXISTS', KEYS[1], 'status') == 1 then
  redis.call('HSET', KEYS[1], 'status', ARGV[4])
  redis.call('HDEL', KEYS[1], 'status_expires')
end
redis.call('PERSIST', KEYS[1])
redis.call('RPUSH', ARGV[2] .. 'q:' .. queue, ARGV[1])
return 1
"""

# KEYS: parked. ARGV: prefix, limit. The parked statuses, most recently parked first.
_PARKED: Final = """
local found = {}
for _, id in ipairs(redis.call('ZRANGE', KEYS[1], 0, tonumber(ARGV[2]) - 1, 'REV')) do
  local status = redis.call('HGET', ARGV[1] .. 'job:' .. id, 'parked')
  if status then table.insert(found, status) end
end
return found
"""

# KEYS: job, inflight. ARGV: id, the stored envelope as the caller read it, the envelope to store.
# Returns 1, or 0 if the job is in flight or its stored envelope is not the one read (nothing
# changed). Only `envelope` is written: the job's place in line, delivery state and status stay.
_REPLACE: Final = """
if redis.call('ZSCORE', KEYS[2], ARGV[1]) then return 0 end
if redis.call('HGET', KEYS[1], 'envelope') ~= ARGV[2] then return 0 end
redis.call('HSET', KEYS[1], 'envelope', ARGV[3])
return 1
"""

# KEYS: inflight, parked, delayed. ARGV: the SCAN pattern of the queue lists (the prefix escaped,
# then "q:*"). The ids of each place a job can be, read in one atomic step: {in-flight ids, parked
# ids, delayed ids and scores (flat), ids in the queue lists}. The queue lists are found by SCAN
# inside the script, so a list Redis deleted when it emptied and a script then made again (a
# requeue, a retry, a take moving due or expired jobs back) is found too. A job always sits in one
# of these places (every script moves it atomically), so none is missed while it moves.
_SNAPSHOT: Final = """
local ready = {}
local cursor = '0'
repeat
  local page = redis.call('SCAN', cursor, 'MATCH', ARGV[1], 'COUNT', 1000)
  cursor = page[1]
  for _, list in ipairs(page[2]) do
    for _, id in ipairs(redis.call('LRANGE', list, 0, -1)) do table.insert(ready, id) end
  end
until cursor == '0'
return {
  redis.call('ZRANGE', KEYS[1], 0, -1),
  redis.call('ZRANGE', KEYS[2], 0, -1),
  redis.call('ZRANGE', KEYS[3], 0, -1, 'WITHSCORES'),
  ready,
}
"""

_READ_BATCH: Final = 500
"""Hashes read per round trip when listing every stored envelope."""

_ANONYMOUS: Final = ActorRef(type="anonymous", id=None, organization_id=None)


async def _result(value: Any) -> Any:
    """What a redis-py command returns (typed as either a value or an awaitable of it)."""
    return await cast(Awaitable[Any], value)


def _number(value: float) -> str:
    return repr(float(value))


class RedisDriver:
    """A `QueueDriver` on Redis or Valkey at `url` (a secret: never logged). `clock` (seconds)
    decides when delayed jobs are due, when in-flight ones are delivered again, and when statuses
    expire."""

    def __init__(
        self,
        url: str,
        *,
        prefix: str = "bast:jobs:",
        status_retention: float = 604_800,
        visibility_margin: float = 30,
        poll_interval: float = 0.5,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.prefix = prefix
        self.status_retention = status_retention
        self.visibility_margin = visibility_margin
        self.poll_interval = poll_interval
        self.clock = clock
        self.closed = False
        # Timeouts, so a half-open connection can never hang a call (or `close`): every script is
        # short, far under SOCKET_TIMEOUT.
        self.redis: aioredis.Redis = aioredis.from_url(
            url,
            decode_responses=True,
            socket_timeout=SOCKET_TIMEOUT,
            socket_connect_timeout=SOCKET_TIMEOUT,
            health_check_interval=HEALTH_CHECK_INTERVAL,
        )
        self._take = self._script(_TAKE)
        self._enqueue = self._script(_ENQUEUE)
        self._ack = self._script(_ACK)
        self._park = self._script(_PARK)
        self._set_status = self._script(_SET_STATUS)
        self._update_status = self._script(_UPDATE_STATUS)
        self._requeue = self._script(_REQUEUE)
        self._parked_statuses = self._script(_PARKED)
        self._replace = self._script(_REPLACE)
        self._snapshot = self._script(_SNAPSHOT)

    def __repr__(self) -> str:
        return f"RedisDriver(prefix={self.prefix!r})"

    def _script(self, source: str) -> AsyncScript:
        return self.redis.register_script(source)

    def job_key(self, job_id: str) -> str:
        return f"{self.prefix}job:{job_id}"

    def _queue_key(self, queue: str) -> str:
        return f"{self.prefix}q:{queue}"

    @property
    def _delayed(self) -> str:
        return f"{self.prefix}delayed"

    @property
    def _in_flight(self) -> str:
        return f"{self.prefix}inflight"

    @property
    def _parked(self) -> str:
        return f"{self.prefix}parked"

    async def queued(self) -> list[Envelope]:
        """Every job waiting to run, due or not (for tests and scripts)."""
        client: Any = self.redis  # redis-py leaves these partly untyped
        ids: list[str] = []
        async for key in client.scan_iter(match=f"{self.prefix}q:*"):
            ids += await client.lrange(key, 0, -1)
        ids += await client.zrange(self._delayed, 0, -1)
        waiting: list[Envelope] = []
        for job_id in ids:
            envelope = await self._stored(job_id)
            if envelope is not None:
                waiting.append(envelope)
        return waiting

    async def _stored(self, job_id: str) -> Envelope | None:
        text, attempt, not_before = await _result(
            self.redis.hmget(self.job_key(job_id), ["envelope", "attempt", "not_before"])
        )
        if text is None:
            return None
        return _envelope(job_id, text, attempt, not_before)

    async def push(self, envelope: Envelope, *, status: JobStatus | None = None) -> bool:
        return await self._enqueue_envelope(envelope, envelope.not_before, mode="push", status=status)

    async def _enqueue_envelope(
        self, envelope: Envelope, not_before: float, *, mode: Literal["push", "retry"], status: JobStatus | None
    ) -> bool:
        job_id = envelope.job_id
        attempt = envelope.attempt + 1 if mode == "retry" else envelope.attempt
        done = await self._enqueue(
            keys=[self.job_key(job_id), self._in_flight, self._delayed, self._queue_key(envelope.queue)],
            args=[
                job_id, envelope.to_json(), envelope.queue, _number(envelope.timeout), str(attempt),
                _number(not_before), _number(self.clock()), mode, str(envelope.delivery), *self._status_args(status),
            ],
        )  # fmt: skip
        return bool(done)

    def _status_args(self, status: JobStatus | None) -> list[str]:
        """A status as the scripts' `write_status` takes it: itself, its expiry time, its expiry in ms."""
        if status is None:
            return ["", "", "0"]
        finished = status.state in FINISHED
        return [
            _dump_status(status),
            _number(self.clock() + self.status_retention) if finished else "",
            str(max(1, math.ceil(self.status_retention * 1000))),
        ]

    async def reserve(self, queues: Sequence[str], *, wait: float) -> Envelope | None:
        if not queues:
            return None
        give_up = time.monotonic() + wait
        while True:
            found = await self._take_next(queues)
            if found is not None:
                return found
            remaining = give_up - time.monotonic()
            if remaining <= 0 or self.closed:
                return None
            await asyncio.sleep(min(self.poll_interval, remaining))
            if self.closed:
                return None

    async def _take_next(self, queues: Sequence[str]) -> Envelope | None:
        while True:
            taken = await self._take(
                keys=[self._delayed, self._in_flight],
                args=[self.prefix, _number(self.clock()), _number(self.visibility_margin), *queues],
            )
            if not taken:
                return None
            job_id, text, attempt, not_before, queue, delivery, corrupt = cast(list[str], taken)
            envelope = None if corrupt == "1" else _envelope(job_id, text, attempt, not_before)
            if envelope is not None:
                return replace(envelope, delivery=int(delivery))
            await self._reject(job_id, queue, delivery)  # never stops the queue: on to the next job

    async def _reject(self, job_id: str, queue: str, delivery: str) -> None:
        """Park an entry that is not an envelope, as `park(..., trusted=False)` would."""
        now = self.clock()
        existing = await self._readable_status(job_id)
        status = None if existing is None else replace(existing, state="failed", error=REJECTED, finished_at=now)
        listed = JobStatus(
            id=job_id, name="", queue=queue, state="failed", attempts=0, done=None, total=None, note=None,
            error=REJECTED, queued_by=_ANONYMOUS, organization_id=None, created_at=now, finished_at=now,
        )  # fmt: skip
        await self._park_status(job_id, delivery, listed, status, envelope=None)

    async def ack(self, envelope: Envelope, *, status: JobStatus | None = None) -> bool:
        done = await self._ack(
            keys=[self.job_key(envelope.job_id), self._in_flight],
            args=[envelope.job_id, str(envelope.delivery), *self._status_args(status)],
        )
        return bool(done)

    async def retry(self, envelope: Envelope, *, delay: float, status: JobStatus | None = None) -> bool:
        return await self._enqueue_envelope(envelope, self.clock() + delay, mode="retry", status=status)

    async def park(
        self, envelope: Envelope, *, state: Literal["failed", "denied"], error: str, trusted: bool = True
    ) -> bool:
        now = self.clock()
        existing = await self._readable_status(envelope.job_id)
        if existing is not None or trusted:
            status = replace(existing or JobStatus.queued(envelope), state=state, error=error, finished_at=now)
            listed = status
        else:
            # Listed among the parked jobs (for operators), but never stored as the job's status:
            # who queued it, and where, are unknown.
            status = None
            listed = replace(
                JobStatus.queued(envelope),
                state=state, error=error, queued_by=_ANONYMOUS, organization_id=None, finished_at=now,
            )  # fmt: skip
        return await self._park_status(
            envelope.job_id, str(envelope.delivery), listed, status, envelope=envelope, trusted=trusted
        )

    async def _park_status(
        self,
        job_id: str,
        delivery: str,
        listed: JobStatus,
        status: JobStatus | None,
        *,
        envelope: Envelope | None,
        trusted: bool = False,
    ) -> bool:
        now = self.clock()
        done = await self._park(
            keys=[self.job_key(job_id), self._in_flight, self._parked],
            args=[
                job_id,
                delivery,
                _dump_status(listed),
                "" if status is None else _dump_status(status),
                _number(now + self.status_retention),
                _number(now),
                "" if envelope is None else envelope.to_json(),
                "" if envelope is None else envelope.queue,
                "" if envelope is None else _number(envelope.timeout),
                "" if envelope is None else _number(envelope.not_before),
                "1" if trusted and envelope is not None else "0",
            ],
        )
        return bool(done)

    async def set_status(self, status: JobStatus) -> None:
        await self._set_status(keys=[self.job_key(status.id)], args=self._status_args(status))

    async def update_status(self, envelope: Envelope, status: JobStatus) -> bool:
        done = await self._update_status(
            keys=[self.job_key(envelope.job_id), self._in_flight],
            args=[envelope.job_id, str(envelope.delivery), *self._status_args(status)],
        )
        return bool(done)

    async def _readable_status(self, job_id: str) -> JobStatus | None:
        """The job's status, a corrupt one counting as none (so it never stops a park or requeue)."""
        try:
            return await self.get_status(job_id)
        except ValueError:
            return None

    async def get_status(self, job_id: str) -> JobStatus | None:
        text, expires = await _result(self.redis.hmget(self.job_key(job_id), ["status", "status_expires"]))
        if text is None or (expires is not None and _float(expires) <= self.clock()):
            return None
        return _load_status(text)

    async def parked(self, limit: int = 100) -> list[JobStatus]:
        if limit <= 0:
            return []
        found = await self._parked_statuses(keys=[self._parked], args=[self.prefix, str(limit)])
        listed: list[JobStatus] = []
        for text in cast(list[str], found):
            try:
                listed.append(_load_status(text))
            except ValueError:  # one corrupt entry never hides the others
                continue
        return listed

    async def ping(self) -> None:
        """Raise if the server cannot be reached (what `panther worker` checks before it starts)."""
        client: Any = self.redis  # redis-py leaves ping partly untyped
        await client.ping()

    async def requeue(self, job_id: str) -> bool:
        existing = await self._readable_status(job_id)
        status = None if existing is None else replace(existing, state="queued", attempts=0, error=None, finished_at=None)
        requeued = await self._requeue(
            keys=[self.job_key(job_id), self._parked],
            args=[job_id, self.prefix, _number(self.clock()), "" if status is None else _dump_status(status)],
        )
        return bool(requeued)

    async def stored_envelopes(self) -> list[tuple[Envelope, Stored]]:
        """Which jobs are where is read in one script, queue lists found inside it, so a job moving
        meanwhile (taken, retried, parked, requeued) is listed in one place or the other, never
        missed. Each job's hash is read after: one that finished in between is left out.

        The script is one blocking call on the server, its time proportional to the keyspace it
        scans and the jobs it lists: fine for an operator's command (`key:status`, `key:reseal`),
        not for a request path."""
        client: Any = self.redis  # redis-py leaves these partly untyped
        snapshot = await self._snapshot(
            keys=[self._in_flight, self._parked, self._delayed], args=[f"{_glob_escape(self.prefix)}q:*"]
        )
        in_flight, parked, delayed, ready = cast(list[list[str]], snapshot)
        now = self.clock()
        where: dict[str, Stored] = {}
        # An id seen twice (queued twice, say) counts where it matters most.
        for job_id in in_flight:
            where.setdefault(job_id, "in_flight")
        for job_id in parked:
            where.setdefault(job_id, "parked")
        for job_id, score in zip(delayed[::2], delayed[1::2], strict=True):
            # Due but not yet moved to its queue (the next take does that): ready, as in the memory driver.
            where.setdefault(job_id, "ready" if _float(score) <= now else "delayed")
        for job_id in ready:
            where.setdefault(job_id, "ready")
        ids = list(where)
        found: list[tuple[Envelope, Stored]] = []
        for start in range(0, len(ids), _READ_BATCH):
            batch = ids[start : start + _READ_BATCH]
            pipe = client.pipeline(transaction=False)
            for job_id in batch:
                pipe.hmget(self.job_key(job_id), ["envelope", "attempt", "not_before", "delivery"])
            for job_id, (text, attempt, not_before, delivery) in zip(batch, await pipe.execute(), strict=True):
                envelope = None if text is None else _envelope(job_id, text, attempt, not_before, delivery)
                if envelope is not None:
                    found.append((envelope, where[job_id]))
        return found

    async def is_parked(self, job_id: str) -> bool:
        # One read of the `parked` set: an id is in it exactly while the job is parked.
        score: float | None = await _result(self.redis.zscore(self._parked, job_id))
        return score is not None

    async def parked_envelope(self, job_id: str) -> tuple[Envelope, JobStatus] | None:
        # The `parked` field exists exactly while the job is parked: one read sees both.
        text, attempt, not_before, delivery, parked = await _result(
            self.redis.hmget(self.job_key(job_id), ["envelope", "attempt", "not_before", "delivery", "parked"])
        )
        if text is None or parked is None:
            return None
        envelope = _envelope(job_id, text, attempt, not_before, delivery)
        if envelope is None:
            return None
        try:
            return envelope, _load_status(parked)
        except ValueError:
            return None

    async def replace_envelope(self, current: Envelope, new: Envelope) -> bool:
        check_replacement(current, new)
        job_id = current.job_id
        text: str | None = await _result(self.redis.hget(self.job_key(job_id), "envelope"))
        if text is None:
            return False
        stored = _envelope(job_id, text, None, None)  # the JSON as stored, its own delivery state
        if stored is None or not same_seal(stored, current):
            return False
        # The JSON keeps the delivery state it carried: the hash's own fields are the ones read.
        written = replace(new, attempt=stored.attempt, not_before=stored.not_before, delivery=stored.delivery)
        done = await self._replace(keys=[self.job_key(job_id), self._in_flight], args=[job_id, text, written.to_json()])
        return bool(done)

    async def claim(self, key: str, *, ttl: float) -> bool:
        client: Any = self.redis
        claimed = await client.set(f"{self.prefix}claim:{key}", "1", nx=True, px=max(1, math.ceil(ttl * 1000)))
        return bool(claimed)

    async def release(self, key: str) -> None:
        client: Any = self.redis
        await client.delete(f"{self.prefix}claim:{key}")

    async def close(self) -> None:
        self.closed = True  # a waiting `reserve` gives up
        await self.redis.aclose(close_connection_pool=True)


def _envelope(
    job_id: str, text: str, attempt: str | None, not_before: str | None, delivery: str | None = None
) -> Envelope | None:
    """The stored envelope with its current delivery state, or None if it is not one (or not this
    job's). `delivery`, the last one given out, is used only if it is a whole number (the take script
    resets one that is not)."""
    try:
        envelope = Envelope.from_json(text)
        if envelope.job_id != job_id:
            return None
        if attempt is not None and int(attempt) < 0:
            return None  # as the take script treats it: corrupt
        return replace(
            envelope,
            attempt=envelope.attempt if attempt is None else int(attempt),
            not_before=envelope.not_before if not_before is None else float(not_before),
            delivery=_whole(delivery, envelope.delivery),
        )
    except (ValueError, TypeError, KeyError):
        return None


def _whole(text: str | None, otherwise: int) -> int:
    """`text` as a whole number from 0, or `otherwise` (none stored, or not one)."""
    if text is None or not (text.isascii() and text.isdigit()):
        return otherwise
    return int(text)


def _glob_escape(text: str) -> str:
    """`text` matched literally in a SCAN pattern."""
    return "".join(f"\\{c}" if c in "*?[]\\" else c for c in text)


def _float(text: str) -> float:
    try:
        return float(text)
    except ValueError:
        return -math.inf  # an unreadable expiry: expired


def _dump_status(status: JobStatus) -> str:
    return json.dumps(asdict(status), sort_keys=True, separators=(",", ":"))


def _load_status(text: str) -> JobStatus:
    """The status `_dump_status` stored (ValueError if it is not one)."""
    try:
        fields: dict[str, Any] = json.loads(text)
        fields["queued_by"] = ActorRef.from_dict(fields["queued_by"])
        return JobStatus(**fields)
    except (TypeError, KeyError) as exc:
        raise ValueError("not a job status") from exc
