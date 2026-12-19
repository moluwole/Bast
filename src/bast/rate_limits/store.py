"""The rate-limit store protocol and the in-memory store.

A store holds one GCRA theoretical arrival time per key and answers a batch of hits atomically: every
hit passes and every TAT advances, or none does. Redis implements the same protocol for deployments
with more than one process; the memory store is the default and is exact only within one process.
"""

import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final, Protocol

from bast.rate_limits.gcra import gcra

MICROS: Final = 1_000_000
"""Microseconds per second: both stores keep TATs and do GCRA in whole microseconds."""


def micros(seconds: float) -> int:
    """`seconds` as whole microseconds."""
    return round(seconds * MICROS)


@dataclass(frozen=True)
class Hit:
    """One limit to charge: the storage key and that limit's GCRA timings, in seconds. `passes`: the limit hands
    being over it to the action (`refuse="pass"`) rather than refusing the call."""

    key: str
    interval: float
    tolerance: float
    passes: bool = False


@dataclass(frozen=True)
class Decision:
    """The outcome of a batch of hits.

    `retry_after` is seconds (0.0 when allowed). `refused` is the index, into the hits given, of the
    refusing hit with the largest wait, or None when allowed. `raised`, on a refusal: whether any refusing hit
    has `passes` False, so the call is refused rather than passed to the action. It defaults to True, so a
    refusal built without it is never let through.
    """

    allowed: bool
    retry_after: float
    refused: int | None
    raised: bool = True


@dataclass(frozen=True)
class Lock:
    """One subject a lockout counts (`lock_attempt`): its storage key, how many attempts pass in a window of
    `window` seconds, and for how many seconds (`duration`) the attempt after them locks it."""

    key: str
    attempts: int
    window: float
    duration: float


class StoreUnavailable(Exception):
    """The backing store could not be reached; the limiter decides whether that fails open or closed."""


class Store(Protocol):
    async def hit(self, hits: Sequence[Hit]) -> Decision:
        """Charge all hits atomically: all pass and are recorded, or none is recorded."""
        ...

    async def first_refusal(self, key: str, ttl: float) -> bool:
        """True the first time `key` is seen within `ttl` seconds, so a burst of refusals logs once."""
        ...

    async def lock_attempt(self, locks: Sequence[Lock]) -> float:
        """Count one attempt on every subject of `locks`, atomically. 0.0: counted, and none of them is locked.
        Otherwise the seconds until the latest of their locks ends, and the attempt is refused: when one was
        already locked nothing is counted (so a locked subject's lock is never lengthened), and when this attempt
        took a subject past its `attempts` that subject is locked for its `duration`, its count forgotten. A count
        lasts `window` seconds from the subject's first attempt."""
        ...

    async def lock_clear(self, keys: Sequence[str], *, unlock: bool) -> None:
        """Forget the counts of `keys`; with `unlock`, their locks too."""
        ...

    async def close(self) -> None: ...


class MemoryStore:
    """Process-local store. Entries are swept lazily, so idle keys cost nothing but a dict slot."""

    SWEEP_EVERY = 1000
    EXPIRE_PER_CALL = 16  # ended lockout entries dropped per `lock_attempt`, from each dict: more than it adds

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._entries: dict[str, int] = {}  # key -> TAT in µs; past its TAT a key equals a missing one
        self._seen: dict[str, float] = {}  # first_refusal key -> remembered until
        # Lockout state, each dict in the order its entries end (one lockout's subjects share a window and a
        # duration, and a restarted entry moves to the back), so expired ones leave from the front a few per call
        # (`_expire`) instead of in a rebuild of the whole dict. An entry held behind a later one is still
        # treated as missing once it has ended.
        # (OrderedDicts: a plain dict's front deletes leave holes its next front lookup scans.)
        self._counts: OrderedDict[str, tuple[int, int]] = OrderedDict()  # lockout key -> (attempts, window end, µs)
        self._locks: OrderedDict[str, int] = OrderedDict()  # lockout key -> locked until, in µs
        self._calls = 0

    async def hit(self, hits: Sequence[Hit]) -> Decision:
        # No awaits below: on one event loop the whole batch is atomic.
        now = micros(self._clock())
        self._tick(now)

        pending: dict[str, int] = {}  # new TATs, so a key repeated in one batch sees its own charge
        worst: int | None = None
        worst_wait = 0
        raised = False
        for index, h in enumerate(hits):
            tat = pending.get(h.key, self._entries.get(h.key))
            # As the Redis store does: at least 1 µs, or a sub-microsecond interval would never refuse.
            allowed, new_tat, retry_after = gcra(tat, now, max(1, micros(h.interval)), micros(h.tolerance))
            if allowed:
                pending[h.key] = new_tat
                continue
            raised = raised or not h.passes
            if worst is None or retry_after > worst_wait:
                worst, worst_wait = index, retry_after
        if worst is not None:
            return Decision(False, worst_wait / MICROS, worst, raised)
        self._entries.update(pending)
        return Decision(True, 0.0, None)

    async def first_refusal(self, key: str, ttl: float) -> bool:
        now = self._clock()
        if self._seen.get(key, 0.0) > now:
            return False
        self._seen[key] = now + ttl
        return True

    async def lock_attempt(self, locks: Sequence[Lock]) -> float:
        # No awaits below: on one event loop the whole batch is atomic.
        now = micros(self._clock())
        self._tick(now)
        self._expire(now)
        waits = [until - now for lock in locks if (until := self._locks.get(lock.key, 0)) > now]
        if waits:
            return max(waits) / MICROS
        longest = 0
        for lock in locks:
            count, ends = self._counts.get(lock.key, (0, 0))
            if ends <= now:
                count, ends = 0, now + max(1, micros(lock.window))
                self._counts.pop(lock.key, None)  # a new window: to the back
            count += 1
            if count > lock.attempts:
                duration = max(1, micros(lock.duration))
                self._locks.pop(lock.key, None)  # an ended lock may still be stored: to the back
                self._locks[lock.key] = now + duration
                self._counts.pop(lock.key, None)
                longest = max(longest, duration)
            else:
                self._counts[lock.key] = (count, ends)
        return longest / MICROS

    async def lock_clear(self, keys: Sequence[str], *, unlock: bool) -> None:
        for key in keys:
            self._counts.pop(key, None)
            if unlock:
                self._locks.pop(key, None)

    async def close(self) -> None:
        self._entries.clear()
        self._seen.clear()
        self._counts.clear()
        self._locks.clear()

    def _tick(self, now: int) -> None:
        self._calls += 1
        if self._calls % self.SWEEP_EVERY == 0:
            self._sweep(now)

    def _expire(self, now: int) -> None:
        """Drop up to `EXPIRE_PER_CALL` ended lockout counts and locks from the front of each dict."""
        counts, locks = self._counts, self._locks
        for _ in range(self.EXPIRE_PER_CALL):
            if not counts or counts[next(iter(counts))][1] > now:
                break
            counts.popitem(last=False)
        for _ in range(self.EXPIRE_PER_CALL):
            if not locks or locks[next(iter(locks))] > now:
                break
            locks.popitem(last=False)

    def _sweep(self, now: int) -> None:
        self._entries = {k: tat for k, tat in self._entries.items() if tat > now}
        seconds = now / MICROS
        self._seen = {k: until for k, until in self._seen.items() if until > seconds}
