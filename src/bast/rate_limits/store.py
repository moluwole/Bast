"""The rate-limit store protocol and the in-memory store.

A store holds one GCRA theoretical arrival time per key and answers a batch of hits atomically: every
hit passes and every TAT advances, or none does. Redis implements the same protocol for deployments
with more than one process; the memory store is the default and is exact only within one process.
"""

import time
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
    """One limit to charge: the storage key and that limit's GCRA timings, in seconds."""

    key: str
    interval: float
    tolerance: float


@dataclass(frozen=True)
class Decision:
    """The outcome of a batch of hits.

    `retry_after` is seconds (0.0 when allowed). `refused` is the index, into the hits given, of the
    refusing hit with the largest wait, or None when allowed.
    """

    allowed: bool
    retry_after: float
    refused: int | None


class StoreUnavailable(Exception):
    """The backing store could not be reached; the limiter decides whether that fails open or closed."""


class Store(Protocol):
    async def hit(self, hits: Sequence[Hit]) -> Decision:
        """Charge all hits atomically: all pass and are recorded, or none is recorded."""
        ...

    async def first_refusal(self, key: str, ttl: float) -> bool:
        """True the first time `key` is seen within `ttl` seconds, so a burst of refusals logs once."""
        ...

    async def close(self) -> None: ...


class MemoryStore:
    """Process-local store. Entries are swept lazily, so idle keys cost nothing but a dict slot."""

    SWEEP_EVERY = 1000

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._entries: dict[str, int] = {}  # key -> TAT in µs; past its TAT a key equals a missing one
        self._seen: dict[str, float] = {}  # first_refusal key -> remembered until
        self._calls = 0

    async def hit(self, hits: Sequence[Hit]) -> Decision:
        # No awaits below: on one event loop the whole batch is atomic.
        now = micros(self._clock())
        self._calls += 1
        if self._calls % self.SWEEP_EVERY == 0:
            self._sweep(now)

        pending: dict[str, int] = {}  # new TATs, so a key repeated in one batch sees its own charge
        worst: int | None = None
        worst_wait = 0
        for index, h in enumerate(hits):
            tat = pending.get(h.key, self._entries.get(h.key))
            # As the Redis store does: at least 1 µs, or a sub-microsecond interval would never refuse.
            allowed, new_tat, retry_after = gcra(tat, now, max(1, micros(h.interval)), micros(h.tolerance))
            if allowed:
                pending[h.key] = new_tat
            elif worst is None or retry_after > worst_wait:
                worst, worst_wait = index, retry_after
        if worst is not None:
            return Decision(False, worst_wait / MICROS, worst)
        self._entries.update(pending)
        return Decision(True, 0.0, None)

    async def first_refusal(self, key: str, ttl: float) -> bool:
        now = self._clock()
        if self._seen.get(key, 0.0) > now:
            return False
        self._seen[key] = now + ttl
        return True

    async def close(self) -> None:
        self._entries.clear()
        self._seen.clear()

    def _sweep(self, now: int) -> None:
        self._entries = {k: tat for k, tat in self._entries.items() if tat > now}
        seconds = now / MICROS
        self._seen = {k: until for k, until in self._seen.items() if until > seconds}
