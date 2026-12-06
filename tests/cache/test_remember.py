"""`remember`'s stampede protection: one computes a missing value, the others wait for it, in one process and
across processes that share Redis."""

import asyncio

import pytest

from bast import hooks
from bast._context import context, system
from bast.cache import cache
from bast.cache.runtime import CacheRuntime
from tests.cache.conftest import PREFIX, MakeRuntime, make_store

SEED = system("test")


async def test_concurrent_misses_compute_once(runtime: CacheRuntime):
    calls = 0

    async def slow() -> int:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return 42

    async def one() -> int:
        async with context(actor=SEED, org=1):
            return await cache.remember("k", slow, ttl=60)

    assert await asyncio.gather(*(one() for _ in range(20))) == [42] * 20
    assert calls == 1


async def test_one_waiter_takes_over_when_the_leader_fails(runtime: CacheRuntime):
    calls = 0

    async def flaky() -> int:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        if calls == 1:
            raise RuntimeError("boom")
        return 7

    async def one() -> int | str:
        async with context(actor=SEED, org=1):
            try:
                return await cache.remember("k", flaky, ttl=60)
            except RuntimeError:
                return "failed"

    results = await asyncio.gather(*(one() for _ in range(5)))
    assert results.count("failed") == 1
    assert results.count(7) == 4
    assert calls == 2  # the leader, then one waiter: not one compute per waiter


async def test_one_waiter_takes_over_when_the_leader_is_cancelled(runtime: CacheRuntime):
    calls = 0
    started = asyncio.Event()

    async def slow() -> int:
        nonlocal calls
        calls += 1
        started.set()
        await asyncio.sleep(0.05 if calls > 1 else 10)
        return 9

    async def one() -> int:
        async with context(actor=SEED, org=1):
            return await cache.remember("k", slow, ttl=60)

    lead = asyncio.create_task(one())
    await started.wait()
    waiters = [asyncio.create_task(one()) for _ in range(10)]
    await asyncio.sleep(0.01)
    lead.cancel()
    assert await asyncio.gather(*waiters) == [9] * 10
    assert calls == 2
    with pytest.raises(asyncio.CancelledError):
        await lead


async def test_two_organizations_never_share_a_computation(runtime: CacheRuntime):
    async def slow(org: int) -> int:
        await asyncio.sleep(0.05)
        return org

    async def one(org: int) -> int:
        async with context(actor=SEED, org=org):
            return await cache.remember("same-key", lambda: slow(org), ttl=60)

    assert await asyncio.gather(one(1), one(2), one(1), one(2)) == [1, 2, 1, 2]


async def test_each_waiter_gets_its_own_copy_of_the_value(runtime: CacheRuntime):
    async def slow() -> dict[str, list[int]]:
        await asyncio.sleep(0.05)
        return {"items": [1]}

    async def one() -> dict[str, list[int]]:
        async with context(actor=SEED, org=1):
            return await cache.remember("k", slow, ttl=60)

    first, second = await asyncio.gather(one(), one())
    first["items"].append(2)
    assert second == {"items": [1]}


async def test_an_invalidation_while_computing_makes_the_stored_value_a_miss(runtime: CacheRuntime):
    """The tags' tokens are read before computing: a write committed meanwhile leaves the entry stale-stamped."""
    calls = 0

    async def compute() -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            async with context(actor=SEED, org=1):
                await cache.invalidate("orders")  # a write lands while the value is computed
        return calls

    async with context(actor=SEED, org=1):
        assert await cache.remember("k", compute, ttl=60, tags=("orders",)) == 1
        assert await cache.remember("k", compute, ttl=60, tags=("orders",)) == 2  # the first was a miss
        assert await cache.remember("k", compute, ttl=60, tags=("orders",)) == 2


async def test_waiters_are_not_cancelled_with_the_leader(runtime: CacheRuntime):
    started = asyncio.Event()

    async def slow() -> int:
        started.set()
        await asyncio.sleep(10)
        return 1

    async def leader() -> None:
        async with context(actor=SEED, org=1):
            await cache.remember("k", slow, ttl=60)

    async def follower() -> int:
        await started.wait()
        async with context(actor=SEED, org=1):
            return await cache.remember("k", lambda: 2, ttl=60)

    lead = asyncio.create_task(leader())
    follow = asyncio.create_task(follower())
    await started.wait()
    await asyncio.sleep(0.01)
    lead.cancel()
    assert await follow == 2
    with pytest.raises(asyncio.CancelledError):
        await lead


async def test_two_processes_sharing_redis_compute_once(redis_url: str):
    """Two runtimes on one Redis prefix stand for two processes: the second waits on the first's lock."""
    first = CacheRuntime(stores={"main": make_store("redis", PREFIX)}, default="main")
    second = CacheRuntime(stores={"main": make_store("redis", PREFIX)}, default="main")
    calls = 0

    async def slow() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.2)
        return "value"

    async def through(runtime: CacheRuntime) -> str:
        hooks.install(hooks.Hooks(features=frozenset({"organizations", "cache"}), cache=runtime))
        async with context(actor=SEED, org=1):
            return await cache.remember("k", slow, ttl=60)

    try:
        a = asyncio.create_task(through(first))
        await asyncio.sleep(0.05)  # the first holds the lock by now
        b = asyncio.create_task(through(second))
        assert await asyncio.gather(a, b) == ["value", "value"]
        assert calls == 1
    finally:
        await first.clear_all()
        await first.close()
        await second.close()


async def test_a_lock_held_too_long_is_given_up(install: MakeRuntime, store_kind: str):
    if store_kind != "redis":
        pytest.skip("the lock is only taken on a shared store")
    runtime = install(lock_timeout=0.2)
    async with context(actor=SEED, org=1):
        # Someone else's lock on the entry that never finishes: this caller computes after lock_timeout.
        key = "o:1:k:k"
        await runtime.stores["main"].add(f"l:{key}", b"1", ttl=5)
        assert await cache.remember("k", lambda: 3, ttl=60) == 3


async def test_a_lapsed_lock_taken_by_another_process_is_not_released_by_this_one(install: MakeRuntime, store_kind: str):
    if store_kind != "redis":
        pytest.skip("the lock is only taken on a shared store")
    runtime = install(lock_timeout=0.1)
    store = runtime.stores["main"]
    lock = "l:o:1:k:k"

    async def slow() -> int:
        await asyncio.sleep(0.25)  # outlives the lock: another process takes it meanwhile
        await store.set(lock, b"theirs", ttl=5)
        return 1

    async with context(actor=SEED, org=1):
        assert await cache.remember("k", slow, ttl=60) == 1
    assert await store.get_many([lock]) == [b"theirs"]


async def test_a_value_too_big_to_cache_does_not_stall_another_process(redis_url: str):
    """Nothing lands for the waiter to read, but the lock is released as the computation ends: the waiter computes
    then, not after `lock_timeout`."""
    first = CacheRuntime(stores={"main": make_store("redis", PREFIX)}, default="main", max_value_bytes=10, lock_timeout=5)
    second = CacheRuntime(stores={"main": make_store("redis", PREFIX)}, default="main", max_value_bytes=10, lock_timeout=5)

    async def slow() -> str:
        await asyncio.sleep(0.2)
        return "x" * 100

    async def through(runtime: CacheRuntime) -> str:
        hooks.install(hooks.Hooks(features=frozenset({"organizations", "cache"}), cache=runtime))
        async with context(actor=SEED, org=1):
            return await cache.remember("big", slow, ttl=60)

    loop = asyncio.get_running_loop()
    try:
        started = loop.time()
        a = asyncio.create_task(through(first))
        await asyncio.sleep(0.05)
        b = asyncio.create_task(through(second))
        assert await asyncio.gather(a, b) == ["x" * 100] * 2
        assert loop.time() - started < 3  # well under lock_timeout (5 s)
    finally:
        await first.clear_all()
        await first.close()
        await second.close()


async def test_a_waiter_looks_again_soon_then_backs_off(runtime: CacheRuntime, monkeypatch: pytest.MonkeyPatch):
    """Another process's computation is often a few milliseconds: the first look comes after 5 ms, and the gaps
    double up to POLL_INTERVAL, so a fast leader does not cost its waiters a 50 ms floor."""
    from bast.cache import runtime as runtime_module
    from bast.cache.runtime import Where

    slept: list[float] = []
    real_sleep = asyncio.sleep

    async def recording(delay: float) -> None:
        slept.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(runtime_module.asyncio, "sleep", recording)
    store = runtime.stores["main"]
    await store.add("l:k", b"someone", ttl=60)  # held by another process that never finishes
    where = Where("main", store, "o:1:", "1")
    monkeypatch.setattr(runtime, "lock_timeout", 0.3)
    await runtime._wait(where, "k", [], "l:k")  # pyright: ignore[reportPrivateUsage]
    assert slept[:5] == [0.005, 0.01, 0.02, 0.04, runtime_module.POLL_INTERVAL]
    assert max(slept) == runtime_module.POLL_INTERVAL
