"""The Redis queue (`QUEUE_DRIVER=redis`, the default): shared by every process of the app, on Redis 7
or Valkey 7/8. Needs the `Bast[jobs]` extra.

Keys (under `prefix`, "bast:jobs:" by default):

- `q:{queue}`: a list of the ids of a queue's jobs that are due;
- `delayed`: a sorted set of the ids of jobs not yet due, scored by `not_before`;
- `inflight`: a sorted set of the ids of reserved jobs, scored by the deadline after which a job
  that was not acknowledged, retried or parked is delivered again (its `timeout` plus
  `job_visibility_margin`): at-least-once delivery, whatever happens to the worker;
- `job:{id}`: a hash of one job: its envelope as it was pushed (`envelope`, the signed JSON, never
  rewritten), its delivery state beside it (`attempt`, `not_before`, which the signature does not
  cover), what routing needs (`queue`, `timeout`), its status (`status`, `status_expires`), and, while
  it is parked, its parked status (`parked`);
- `parked`: a sorted set of the ids of parked jobs, scored by when they were parked.

Every change that touches more than one key is one Lua script, so it is atomic: above all, moving
the due delayed jobs and the expired in-flight ones back to their queues, then taking the next job
and marking it in flight, is a single script, so two workers never take the same job. `reserve`
polls that script (every `poll_interval` seconds, until `wait` is over) rather than blocking in
`BLMPOP`: a blocking pop could not mark the job in flight in the same step (a worker dying between
the two would lose it), and would not see delayed jobs fall due while it waits. Scripts use only
commands Redis 7 and Valkey 7/8 both have, and build the per-job and per-queue key names
themselves, so they need a single Redis (or Valkey) server, not a cluster.

Statuses: a finished status expires after `status_retention` seconds (the job's hash gets that
expiry; the driver's `clock` decides it as well, so a test clock sees it expire). A parked job's hash
does not expire, so it can always be queued again, but its status still stops being readable
after the retention, as with the memory driver.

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
from bast.jobs.envelope import FINISHED, REJECTED, Envelope, JobStatus

_PROMOTE_LIMIT: Final = 1000
"""At most this many delayed, and as many expired in-flight, jobs are moved back per reserve."""

# KEYS: delayed, inflight. ARGV: prefix, now, visibility margin, queue names (earliest first).
# Returns {id, envelope, attempt, not_before, queue}, or false when no queue has a due job.
_TAKE: Final = """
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
    redis.call('HINCRBY', key, 'attempt', 1)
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
      return {id, job[1], job[3] or '0', job[4] or ARGV[2], ARGV[i]}
    end
  end
end
return false
""" % {"limit": _PROMOTE_LIMIT}

# KEYS: job, inflight, delayed, queue list. ARGV: id, envelope, queue, timeout, attempt,
# not_before, now, "replace" (push: store this envelope) or "keep" (retry: keep the stored one).
_ENQUEUE: Final = """
redis.call('ZREM', KEYS[2], ARGV[1])
if ARGV[8] == 'replace' then
  redis.call('HSET', KEYS[1], 'envelope', ARGV[2])
else
  redis.call('HSETNX', KEYS[1], 'envelope', ARGV[2])
end
redis.call('HSET', KEYS[1], 'queue', ARGV[3], 'timeout', ARGV[4], 'attempt', ARGV[5], 'not_before', ARGV[6])
redis.call('PERSIST', KEYS[1])
if tonumber(ARGV[6]) <= tonumber(ARGV[7]) then
  redis.call('RPUSH', KEYS[4], ARGV[1])
else
  redis.call('ZADD', KEYS[3], ARGV[6], ARGV[1])
end
"""

# KEYS: job, inflight. ARGV: id.
_ACK: Final = """
redis.call('ZREM', KEYS[2], ARGV[1])
redis.call('HDEL', KEYS[1], 'envelope', 'queue', 'timeout', 'attempt', 'not_before')
if redis.call('HEXISTS', KEYS[1], 'status') == 0 then redis.call('DEL', KEYS[1]) end
"""

# KEYS: job, inflight, parked. ARGV: id, parked status, status ('' for none), status expires,
# parked at, then envelope, queue, timeout, attempt and not_before ('' for an entry that is not an
# envelope: what is stored is kept).
_PARK: Final = """
redis.call('ZREM', KEYS[2], ARGV[1])
if ARGV[6] ~= '' then
  -- The envelope as it was pushed is kept; this one is stored only if none is.
  redis.call('HSETNX', KEYS[1], 'envelope', ARGV[6])
  redis.call('HSETNX', KEYS[1], 'queue', ARGV[7])
  redis.call('HSETNX', KEYS[1], 'timeout', ARGV[8])
  redis.call('HSET', KEYS[1], 'attempt', ARGV[9], 'not_before', ARGV[10])
end
redis.call('HSET', KEYS[1], 'parked', ARGV[2])
if ARGV[3] ~= '' then redis.call('HSET', KEYS[1], 'status', ARGV[3], 'status_expires', ARGV[4]) end
redis.call('PERSIST', KEYS[1])
redis.call('ZADD', KEYS[3], ARGV[5], ARGV[1])
"""

# KEYS: job. ARGV: status, expires at ('' while unfinished), expiry in milliseconds.
_SET_STATUS: Final = """
if ARGV[2] == '' then
  redis.call('HSET', KEYS[1], 'status', ARGV[1])
  redis.call('HDEL', KEYS[1], 'status_expires')
  redis.call('PERSIST', KEYS[1])
else
  redis.call('HSET', KEYS[1], 'status', ARGV[1], 'status_expires', ARGV[2])
  if redis.call('HEXISTS', KEYS[1], 'parked') == 0 then redis.call('PEXPIRE', KEYS[1], ARGV[3]) end
end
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
        self.redis: aioredis.Redis = aioredis.from_url(url, decode_responses=True)
        self._take = self._script(_TAKE)
        self._enqueue = self._script(_ENQUEUE)
        self._ack = self._script(_ACK)
        self._park = self._script(_PARK)
        self._set_status = self._script(_SET_STATUS)
        self._requeue = self._script(_REQUEUE)
        self._parked_statuses = self._script(_PARKED)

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

    async def push(self, envelope: Envelope) -> None:
        await self._enqueue_envelope(envelope, envelope.not_before, mode="replace")

    async def _enqueue_envelope(self, envelope: Envelope, not_before: float, *, mode: str) -> None:
        job_id = envelope.job_id
        await self._enqueue(
            keys=[self.job_key(job_id), self._in_flight, self._delayed, self._queue_key(envelope.queue)],
            args=[
                job_id, envelope.to_json(), envelope.queue, _number(envelope.timeout), str(envelope.attempt),
                _number(not_before), _number(self.clock()), mode,
            ],
        )  # fmt: skip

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
            job_id, text, attempt, not_before, queue = cast(list[str], taken)
            envelope = _envelope(job_id, text, attempt, not_before)
            if envelope is not None:
                return envelope
            await self._reject(job_id, queue)  # never stops the queue: on to the next job

    async def _reject(self, job_id: str, queue: str) -> None:
        """Park an entry that is not an envelope, as `park(..., trusted=False)` would."""
        now = self.clock()
        try:
            existing = await self.get_status(job_id)
        except ValueError:
            existing = None
        status = None if existing is None else replace(existing, state="failed", error=REJECTED, finished_at=now)
        listed = JobStatus(
            id=job_id, name="", queue=queue, state="failed", attempts=0, done=None, total=None, note=None,
            error=REJECTED, queued_by=_ANONYMOUS, organization_id=None, created_at=now, finished_at=now,
        )  # fmt: skip
        await self._park_status(job_id, listed, status, envelope=None)

    async def ack(self, envelope: Envelope) -> None:
        await self._ack(keys=[self.job_key(envelope.job_id), self._in_flight], args=[envelope.job_id])

    async def retry(self, envelope: Envelope, *, delay: float) -> None:
        again = replace(envelope, attempt=envelope.attempt + 1)
        await self._enqueue_envelope(again, self.clock() + delay, mode="keep")

    async def park(
        self, envelope: Envelope, *, state: Literal["failed", "denied"], error: str, trusted: bool = True
    ) -> None:
        now = self.clock()
        existing = await self.get_status(envelope.job_id)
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
        await self._park_status(envelope.job_id, listed, status, envelope=envelope)

    async def _park_status(
        self, job_id: str, listed: JobStatus, status: JobStatus | None, *, envelope: Envelope | None
    ) -> None:
        now = self.clock()
        await self._park(
            keys=[self.job_key(job_id), self._in_flight, self._parked],
            args=[
                job_id,
                _dump_status(listed),
                "" if status is None else _dump_status(status),
                _number(now + self.status_retention),
                _number(now),
                "" if envelope is None else envelope.to_json(),
                "" if envelope is None else envelope.queue,
                "" if envelope is None else _number(envelope.timeout),
                "" if envelope is None else str(envelope.attempt),
                "" if envelope is None else _number(envelope.not_before),
            ],
        )

    async def set_status(self, status: JobStatus) -> None:
        finished = status.state in FINISHED
        await self._set_status(
            keys=[self.job_key(status.id)],
            args=[
                _dump_status(status),
                _number(self.clock() + self.status_retention) if finished else "",
                str(max(1, math.ceil(self.status_retention * 1000))),
            ],
        )

    async def get_status(self, job_id: str) -> JobStatus | None:
        text, expires = await _result(self.redis.hmget(self.job_key(job_id), ["status", "status_expires"]))
        if text is None or (expires is not None and float(expires) <= self.clock()):
            return None
        return _load_status(text)

    async def parked(self, limit: int = 100) -> list[JobStatus]:
        if limit <= 0:
            return []
        found = await self._parked_statuses(keys=[self._parked], args=[self.prefix, str(limit)])
        return [_load_status(text) for text in cast(list[str], found)]

    async def requeue(self, job_id: str) -> bool:
        existing = await self.get_status(job_id)
        status = None if existing is None else replace(existing, state="queued", attempts=0, error=None, finished_at=None)
        requeued = await self._requeue(
            keys=[self.job_key(job_id), self._parked],
            args=[job_id, self.prefix, _number(self.clock()), "" if status is None else _dump_status(status)],
        )
        return bool(requeued)

    async def close(self) -> None:
        self.closed = True  # a waiting `reserve` gives up
        await self.redis.aclose(close_connection_pool=True)


def _envelope(job_id: str, text: str, attempt: str | None, not_before: str | None) -> Envelope | None:
    """The stored envelope with its current delivery state, or None if it is not one (or not this
    job's)."""
    try:
        envelope = Envelope.from_json(text)
        if envelope.job_id != job_id:
            return None
        return replace(
            envelope,
            attempt=envelope.attempt if attempt is None else int(attempt),
            not_before=envelope.not_before if not_before is None else float(not_before),
        )
    except (ValueError, TypeError, KeyError):
        return None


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
