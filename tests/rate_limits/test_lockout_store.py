"""The rate-limit store's lockout counters (design 17tnw2buww3, 4.1): `lock_attempt` counts one attempt on each
subject of a batch, atomically, and refuses a locked subject without counting it; `lock_clear` forgets the counts
(after a success) and, with `unlock`, the locks too (after a password reset). The memory store runs on a fake
clock; the Redis store on the server's clock, so its tests use whole seconds and approximate waits."""

import asyncio
import gc
import statistics
import time
from collections.abc import AsyncIterator

import pytest
import redis.asyncio as aioredis

from bast.rate_limits.redis_store import RedisStore
from bast.rate_limits.store import Lock, MemoryStore, StoreUnavailable
from tests.conftest import REDIS_PREFIX

PREFIX = f"{REDIS_PREFIX}rl:"


@pytest.fixture
def now() -> list[float]:
    return [0.0]


@pytest.fixture
def memory(now: list[float]) -> MemoryStore:
    return MemoryStore(clock=lambda: now[0])


@pytest.fixture
async def redis_store(redis_url: str) -> AsyncIterator[RedisStore]:
    store = RedisStore(redis_url, prefix=PREFIX, timeout=5.0)
    yield store
    await store.close()


def _lock(key: str = "a", attempts: int = 3, window: float = 60.0, duration: float = 120.0) -> Lock:
    return Lock(key, attempts, window, duration)


# --- the memory store -------------------------------------------------------------------------------------------


async def test_attempts_up_to_the_limit_pass_then_the_next_locks(memory: MemoryStore):
    for _ in range(3):
        assert await memory.lock_attempt([_lock()]) == 0.0
    assert await memory.lock_attempt([_lock()]) == pytest.approx(120.0)


async def test_a_locked_subject_is_refused_without_lengthening_the_lock(memory: MemoryStore, now: list[float]):
    for _ in range(4):
        await memory.lock_attempt([_lock()])
    now[0] = 100.0
    assert await memory.lock_attempt([_lock()]) == pytest.approx(20.0)  # still the first lock's end
    now[0] = 120.0
    assert await memory.lock_attempt([_lock()]) == 0.0  # the lock is over and a fresh window starts
    for _ in range(2):
        assert await memory.lock_attempt([_lock()]) == 0.0


async def test_the_count_is_a_window_from_the_first_attempt(memory: MemoryStore, now: list[float]):
    for _ in range(3):
        assert await memory.lock_attempt([_lock()]) == 0.0
    now[0] = 60.0
    for _ in range(3):
        assert await memory.lock_attempt([_lock()]) == 0.0


async def test_a_batch_counts_every_subject_or_none(memory: MemoryStore):
    pair, ceiling = _lock("pair", attempts=1), _lock("email", attempts=4)
    assert await memory.lock_attempt([pair, ceiling]) == 0.0
    assert await memory.lock_attempt([pair, ceiling]) == pytest.approx(120.0)  # the pair locks
    # The ceiling was counted twice; the pair's lock refuses before anything else is counted.
    assert await memory.lock_attempt([pair, ceiling]) == pytest.approx(120.0)
    for _ in range(2):
        assert await memory.lock_attempt([_lock("other"), ceiling]) == 0.0
    assert await memory.lock_attempt([_lock("other"), ceiling]) == pytest.approx(120.0)  # the ceiling locks


async def test_clear_forgets_the_count_but_not_a_lock(memory: MemoryStore):
    for _ in range(3):
        await memory.lock_attempt([_lock("a"), _lock("b")])
    await memory.lock_attempt([_lock("b")])  # b locks
    await memory.lock_clear(["a", "b"], unlock=False)
    for _ in range(3):
        assert await memory.lock_attempt([_lock("a")]) == 0.0
    assert await memory.lock_attempt([_lock("b")]) > 0


async def test_clear_with_unlock_lifts_the_lock(memory: MemoryStore):
    for _ in range(4):
        await memory.lock_attempt([_lock()])
    await memory.lock_clear(["a"], unlock=True)
    for _ in range(3):
        assert await memory.lock_attempt([_lock()]) == 0.0


async def test_concurrent_attempts_pass_the_gate_at_most_the_limit(memory: MemoryStore):
    answers = await asyncio.gather(*(memory.lock_attempt([_lock()]) for _ in range(20)))
    assert sum(1 for wait in answers if wait == 0.0) == 3


async def test_idle_counters_are_swept(memory: MemoryStore, now: list[float]):
    await memory.lock_attempt([_lock("gone")])
    now[0] = 1000.0
    for index in range(MemoryStore.SWEEP_EVERY):
        await memory.hit([])  # any call sweeps
        del index
    await memory.lock_attempt([_lock("other")])
    assert "gone" not in memory._counts  # pyright: ignore[reportPrivateUsage]


async def test_expired_subjects_are_dropped_a_few_per_call_without_a_full_sweep(now: list[float]):
    # A flood of distinct emails must not leave a periodic rebuild of every entry on the event loop: expired
    # counts and locks go from the front of the store a few at a time, on each call.
    memory = MemoryStore(clock=lambda: now[0])
    memory.SWEEP_EVERY = 10**9  # pyright: ignore[reportAttributeAccessIssue]  # no periodic sweep in this test
    for i in range(500):
        await memory.lock_attempt([_lock(f"count{i}", attempts=5)])
    for i in range(50):
        for _ in range(4):
            await memory.lock_attempt([_lock(f"lock{i}")])
    now[0] = 1000.0  # every window and lock is over
    for _ in range(100):
        await memory.lock_attempt([_lock("fresh", attempts=10**6)])
    stored = memory._counts.keys() | memory._locks.keys()  # pyright: ignore[reportPrivateUsage]
    assert stored == {"fresh"}


async def test_a_restarted_window_or_lock_moves_its_subject_behind_live_ones(now: list[float]):
    memory = MemoryStore(clock=lambda: now[0])
    memory.SWEEP_EVERY = 10**9  # pyright: ignore[reportAttributeAccessIssue]
    await memory.lock_attempt([_lock("early", attempts=5)])
    now[0] = 30.0
    await memory.lock_attempt([_lock("later", attempts=5)])
    now[0] = 61.0  # early's window is over, later's is not
    await memory.lock_attempt([_lock("early", attempts=5)])  # restarts early's window: it ends at 121 now
    now[0] = 95.0  # later's window is over; early's restarted one is not
    await memory.lock_attempt([_lock("other", attempts=5)])
    assert "later" not in memory._counts  # pyright: ignore[reportPrivateUsage]  # not held behind early
    assert "early" in memory._counts  # pyright: ignore[reportPrivateUsage]


@pytest.mark.serial
async def test_a_flood_of_new_subjects_over_many_windows_stays_cheap_per_call(now: list[float]):
    # Distinct emails for six windows on end, 20k live: expiring from the front must stay O(1) per call. A plain
    # dict's front deletes leave holes the next front lookup scans (a median of about 40 µs a call here; 2.5 µs
    # with OrderedDicts). The median is bounded, at 15 µs, so a loaded runner's pauses do not count.
    memory = MemoryStore(clock=lambda: now[0])
    live, windows = 20_000, 6
    step = 900 / live
    gc.disable()
    try:
        spent: list[float] = []
        for i in range(live * windows):
            now[0] = i * step
            locks = [Lock(f"pair{i}", 5, 900, 900), Lock(f"email{i}", 20, 900, 900)]
            started = time.perf_counter()
            await memory.lock_attempt(locks)
            if i >= live * 2:  # past the first windows, when expiring keeps pace with the flood
                spent.append(time.perf_counter() - started)
    finally:
        gc.enable()
    median = statistics.median(spent)
    assert median < 15e-6, f"{median * 1e6:.1f} µs a call"
    assert len(memory._counts) <= 2 * live + 2 * MemoryStore.EXPIRE_PER_CALL  # pyright: ignore[reportPrivateUsage]


# --- the Redis store --------------------------------------------------------------------------------------------


async def test_redis_attempts_up_to_the_limit_pass_then_the_next_locks(redis_store: RedisStore):
    for _ in range(3):
        assert await redis_store.lock_attempt([_lock()]) == 0.0
    assert await redis_store.lock_attempt([_lock()]) == pytest.approx(120.0, abs=1.0)
    assert await redis_store.lock_attempt([_lock()]) == pytest.approx(120.0, abs=1.0)


async def test_redis_batch_counts_every_subject_or_none(redis_store: RedisStore):
    pair, ceiling = _lock("pair", attempts=1), _lock("email", attempts=4)
    assert await redis_store.lock_attempt([pair, ceiling]) == 0.0
    assert await redis_store.lock_attempt([pair, ceiling]) > 0
    assert await redis_store.lock_attempt([pair, ceiling]) > 0
    for _ in range(2):
        assert await redis_store.lock_attempt([_lock("other"), ceiling]) == 0.0
    assert await redis_store.lock_attempt([_lock("other"), ceiling]) > 0


async def test_redis_keys_expire(redis_store: RedisStore, redis_url: str):
    client = aioredis.from_url(redis_url)
    count, lock = f"{PREFIX}lockout:count:a", f"{PREFIX}lockout:lock:a"
    try:
        await redis_store.lock_attempt([_lock(window=30.0, duration=60.0)])
        assert 0 < await client.pttl(count) <= 30_000
        for _ in range(3):
            await redis_store.lock_attempt([_lock(window=30.0, duration=60.0)])
        assert await client.pttl(count) == -2  # forgotten when the lock started
        assert 0 < await client.pttl(lock) <= 60_000
    finally:
        await client.aclose()


async def test_redis_clear_and_unlock(redis_store: RedisStore):
    for _ in range(4):
        await redis_store.lock_attempt([_lock()])
    await redis_store.lock_clear(["a"], unlock=False)
    assert await redis_store.lock_attempt([_lock()]) > 0
    await redis_store.lock_clear(["a"], unlock=True)
    assert await redis_store.lock_attempt([_lock()]) == 0.0


async def test_redis_concurrent_attempts_pass_the_gate_at_most_the_limit(redis_store: RedisStore):
    answers = await asyncio.gather(*(redis_store.lock_attempt([_lock()]) for _ in range(20)))
    assert sum(1 for wait in answers if wait == 0.0) == 3


async def test_redis_unreachable_raises_store_unavailable():
    store = RedisStore("redis://127.0.0.1:1", timeout=0.2)
    try:
        with pytest.raises(StoreUnavailable):
            await store.lock_attempt([_lock()])
        with pytest.raises(StoreUnavailable):
            await store.lock_clear(["a"], unlock=True)
    finally:
        await store.close()
