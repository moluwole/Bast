"""The in-process queue (`QUEUE_DRIVER=memory`): for tests and scripts, where the app that queues
the jobs also runs them (`bast.jobs.run_pending`). Nothing survives the process."""

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Literal

from bast.actors import ActorRef
from bast.jobs.drivers import Stored, check_replacement, same_seal
from bast.jobs.envelope import FINISHED, Envelope, JobStatus


class MemoryDriver:
    """A `QueueDriver` holding everything in this process. Envelopes are kept as their JSON, as a
    shared store would keep them. `clock` (seconds) decides when delayed jobs are due and statuses
    expire: a test can pass one it advances itself."""

    def __init__(
        self,
        *,
        status_retention: float,
        visibility_margin: float,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.clock = clock
        self.status_retention = status_retention
        self.visibility_margin = visibility_margin
        self._ready: dict[str, str] = {}  # job id -> envelope JSON, in the order queued
        self._in_flight: dict[str, tuple[str, float]] = {}  # job id -> (envelope JSON, deadline)
        self._parked: dict[str, tuple[str, JobStatus]] = {}
        self._statuses: dict[str, tuple[JobStatus, float | None]] = {}  # job id -> (status, expires at)
        self._deliveries: dict[str, int] = {}  # job id -> the last delivery given out (never goes down)
        self._claims: dict[str, float] = {}  # key -> when the claim expires
        self._pushed = asyncio.Event()

    def queued(self) -> list[Envelope]:
        """Every job waiting to run, due or not (for tests and scripts)."""
        return [Envelope.from_json(text) for text in self._ready.values()]

    async def push(self, envelope: Envelope, *, status: JobStatus | None = None) -> bool:
        if self._exists(envelope.job_id):  # no await before the change below: atomic in one event loop
            return False
        if status is not None:
            self._store_status(status)
        self._queue(envelope)
        return True

    def _exists(self, job_id: str) -> bool:
        """Whether the job exists: waiting, in flight, parked, or finished with its status kept."""
        status = self._status(job_id)
        return (
            job_id in self._ready or job_id in self._in_flight or job_id in self._parked
            or (status is not None and status.state in FINISHED)
        )  # fmt: skip

    def _queue(self, envelope: Envelope) -> None:
        self._ready[envelope.job_id] = envelope.to_json()
        self._pushed.set()

    def _current(self, envelope: Envelope) -> bool:
        """Whether `envelope` is its job's current delivery (in flight, and the last one given out)."""
        return envelope.job_id in self._in_flight and self._deliveries.get(envelope.job_id) == envelope.delivery

    async def reserve(self, queues: Sequence[str], *, wait: float) -> Envelope | None:
        found = self._take(queues)
        if found is None and wait > 0:
            self._pushed.clear()
            try:
                await asyncio.wait_for(self._pushed.wait(), wait)
            except TimeoutError:
                return None
            found = self._take(queues)
        return found

    def _take(self, queues: Sequence[str]) -> Envelope | None:
        now = self.clock()
        for job_id, (text, deadline) in list(self._in_flight.items()):
            if deadline <= now:  # never settled: deliver it again
                del self._in_flight[job_id]
                envelope = Envelope.from_json(text)
                self._ready[job_id] = replace(envelope, attempt=envelope.attempt + 1).to_json()
        waiting = [Envelope.from_json(text) for text in self._ready.values()]
        for queue in queues:
            due = [envelope for envelope in waiting if envelope.queue == queue and envelope.not_before <= now]
            if due:
                envelope = min(due, key=lambda e: e.not_before)
                text = self._ready.pop(envelope.job_id)
                self._in_flight[envelope.job_id] = (text, now + envelope.timeout + self.visibility_margin)
                delivery = self._deliveries.get(envelope.job_id, 0) + 1
                self._deliveries[envelope.job_id] = delivery
                return replace(envelope, delivery=delivery)
        return None

    # The fenced calls below do not await between checking the delivery and changing it: in one
    # event loop, that is atomic.

    async def ack(self, envelope: Envelope, *, status: JobStatus | None = None) -> bool:
        if not self._current(envelope):
            return False
        del self._in_flight[envelope.job_id]
        if status is not None:
            self._store_status(status)
        return True

    async def retry(self, envelope: Envelope, *, delay: float, status: JobStatus | None = None) -> bool:
        if not self._current(envelope):
            return False
        del self._in_flight[envelope.job_id]
        if status is not None:
            self._store_status(status)
        again = replace(envelope, attempt=envelope.attempt + 1, not_before=self.clock() + delay)
        self._ready[envelope.job_id] = again.to_json()
        self._pushed.set()
        return True

    async def park(
        self, envelope: Envelope, *, state: Literal["failed", "denied"], error: str, trusted: bool = True
    ) -> bool:
        if not self._current(envelope):
            return False
        del self._in_flight[envelope.job_id]
        existing = self._status(envelope.job_id)
        if existing is not None or trusted:
            status = replace(existing or JobStatus.queued(envelope), state=state, error=error, finished_at=self.clock())
            self._store_status(status)
        else:
            # Listed among the parked jobs (for operators), but never stored as the job's status:
            # who queued it, and where, are unknown.
            status = replace(
                JobStatus.queued(envelope),
                state=state,
                error=error,
                queued_by=ActorRef(type="anonymous", id=None, organization_id=None),
                organization_id=None,
                finished_at=self.clock(),
            )
        self._parked[envelope.job_id] = (envelope.to_json(), status)
        return True

    async def set_status(self, status: JobStatus) -> None:
        existing = self._status(status.id)
        if existing is not None and existing.state in FINISHED and status.state not in FINISHED:
            return  # never brings a finished job back to life
        self._store_status(status)

    async def update_status(self, envelope: Envelope, status: JobStatus) -> bool:
        if not self._current(envelope):
            return False
        self._store_status(status)
        return True

    def _store_status(self, status: JobStatus) -> None:
        expires = self.clock() + self.status_retention if status.state in FINISHED else None
        self._statuses[status.id] = (status, expires)

    async def get_status(self, job_id: str) -> JobStatus | None:
        return self._status(job_id)

    def _status(self, job_id: str) -> JobStatus | None:
        stored = self._statuses.get(job_id)
        if stored is None:
            return None
        status, expires = stored
        if expires is not None and expires <= self.clock():
            del self._statuses[job_id]
            return None
        return status

    async def parked(self, limit: int = 100) -> list[JobStatus]:
        return [status for _, status in reversed(self._parked.values())][:limit]

    async def requeue(self, job_id: str) -> bool:
        stored = self._parked.pop(job_id, None)
        if stored is None:
            return False
        envelope = replace(Envelope.from_json(stored[0]), attempt=0, not_before=self.clock())
        existing = self._status(job_id)
        if existing is not None:
            self._store_status(replace(existing, state="queued", attempts=0, error=None, finished_at=None))
        self._queue(envelope)
        return True

    async def stored_envelopes(self) -> list[tuple[Envelope, Stored]]:
        now = self.clock()
        found: list[tuple[Envelope, Stored]] = []
        for text in self._ready.values():
            envelope = self._readable(text)
            if envelope is not None:
                found.append((envelope, "ready" if envelope.not_before <= now else "delayed"))
        for text, _ in self._in_flight.values():
            envelope = self._readable(text)
            if envelope is not None:
                found.append((envelope, "in_flight"))
        for text, _ in self._parked.values():
            envelope = self._readable(text)
            if envelope is not None:
                found.append((envelope, "parked"))
        return found

    async def is_parked(self, job_id: str) -> bool:
        return job_id in self._parked

    async def parked_envelope(self, job_id: str) -> tuple[Envelope, JobStatus] | None:
        stored = self._parked.get(job_id)
        if stored is None:
            return None
        envelope = self._readable(stored[0])
        return None if envelope is None else (envelope, stored[1])

    def _readable(self, text: str) -> Envelope | None:
        """The stored envelope with the last delivery given out, or None if the entry is not one."""
        envelope = _readable(text)
        if envelope is None:
            return None
        return replace(envelope, delivery=self._deliveries.get(envelope.job_id, envelope.delivery))

    async def replace_envelope(self, current: Envelope, new: Envelope) -> bool:
        check_replacement(current, new)
        job_id = current.job_id
        # No await from here on: atomic in one event loop. An in-flight job is in neither dict.
        if job_id in self._ready:
            text = self._ready[job_id]
        elif job_id in self._parked:
            text = self._parked[job_id][0]
        else:
            return False
        stored = _readable(text)
        if stored is None or not same_seal(stored, current):
            return False
        written = replace(new, attempt=stored.attempt, not_before=stored.not_before, delivery=stored.delivery).to_json()
        if job_id in self._ready:
            self._ready[job_id] = written  # an existing key keeps its place in line
        else:
            self._parked[job_id] = (written, self._parked[job_id][1])
        return True

    async def claim(self, key: str, *, ttl: float) -> bool:
        now = self.clock()
        expires = self._claims.get(key)
        if expires is not None and expires > now:
            return False
        self._claims = {k: e for k, e in self._claims.items() if e > now}  # forget the expired
        self._claims[key] = now + ttl
        return True

    async def release(self, key: str) -> None:
        self._claims.pop(key, None)

    async def ping(self) -> None:
        return None  # in this process: always there

    async def close(self) -> None:
        self._pushed.set()  # wake a waiting `reserve`


def _readable(text: str) -> Envelope | None:
    """The stored envelope, or None if the entry is not one."""
    try:
        return Envelope.from_json(text)
    except (ValueError, TypeError, KeyError):
        return None
