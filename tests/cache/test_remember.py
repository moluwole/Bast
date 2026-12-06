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


async def test_waiters_compute_themselves_when_the_leader_fails(runtime: CacheRuntime):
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
        key = f"o:1:k:k"
        await runtime.stores["main"].add(f"l:{key}", b"1", ttl=5)
        assert await cache.remember("k", lambda: 3, ttl=60) == 3
