"""The cache stores: the memory store, and the Redis store against a real Redis/Valkey (`TEST_REDIS_URL`).
Both answer the same contract; the Redis-only tests cover outages."""

import asyncio
from collections.abc import AsyncIterator

import pytest

from bast.cache.store import MemoryStore, Store, StoreUnavailable
from tests.conftest import REDIS_PREFIX

PREFIX = f"{REDIS_PREFIX}cache:"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(params=["memory", "redis"])
async def store(request: pytest.FixtureRequest) -> AsyncIterator[Store]:
    if request.param == "memory":
        s: Store = MemoryStore()
    else:
        from bast.cache.redis_store import RedisStore

        url: str = request.getfixturevalue("redis_url")
        s = RedisStore(url, prefix=PREFIX, timeout=5.0)
    yield s
    await s.close()


async def test_missing_keys_read_as_none(store: Store):
    assert await store.get_many(["a", "b"]) == [None, None]


async def test_set_then_get_many_in_order(store: Store):
    await store.set("a", b"1", ttl=60)
    await store.set("b", b"2", ttl=60)
    assert await store.get_many(["b", "missing", "a"]) == [b"2", None, b"1"]


async def test_set_overwrites(store: Store):
    await store.set("a", b"1", ttl=60)
    await store.set("a", b"2", ttl=60)
    assert await store.get_many(["a"]) == [b"2"]


async def test_delete_removes_and_counts(store: Store):
    await store.set("a", b"1", ttl=60)
    assert await store.delete(["a", "missing"]) == 1
    assert await store.get_many(["a"]) == [None]


async def test_add_sets_only_when_absent_and_returns_the_existing_value(store: Store):
    assert await store.add("t", b"first", ttl=None) is None
    assert await store.add("t", b"second", ttl=None) == b"first"
    assert await store.get_many(["t"]) == [b"first"]


async def test_incr_counts_from_zero(store: Store):
    assert await store.incr("n", 1, ttl=60) == 1
    assert await store.incr("n", 5, ttl=60) == 6
    assert await store.incr("n", -2, ttl=60) == 4
    assert await store.get_many(["n"]) == [b"4"]


async def test_clear_removes_everything(store: Store):
    await store.set("a", b"1", ttl=60)
    await store.add("t", b"x", ttl=None)
    await store.clear()
    assert await store.get_many(["a", "t"]) == [None, None]


async def test_entries_expire_after_their_ttl():
    clock = Clock()
    store = MemoryStore(clock=clock)
    await store.set("a", b"1", ttl=10)
    await store.incr("n", 1, ttl=10)
    await store.add("l", b"x", ttl=10)
    clock.now += 9.9
    assert await store.get_many(["a", "n", "l"]) == [b"1", b"1", b"x"]
    clock.now += 0.2
    assert await store.get_many(["a", "n", "l"]) == [None, None, None]
    assert await store.add("l", b"y", ttl=10) is None  # an expired entry counts as absent


async def test_incr_keeps_the_ttl_set_when_the_counter_was_made():
    clock = Clock()
    store = MemoryStore(clock=clock)
    await store.incr("n", 1, ttl=10)
    clock.now += 8
    await store.incr("n", 1, ttl=10)  # not extended
    clock.now += 3
    assert await store.get_many(["n"]) == [None]


async def test_memory_store_evicts_the_least_recently_used_past_its_cap():
    store = MemoryStore(max_entries=2)
    await store.set("a", b"1", ttl=60)
    await store.set("b", b"2", ttl=60)
    await store.get_many(["a"])  # a is now the most recently used
    await store.set("c", b"3", ttl=60)
    assert await store.get_many(["a", "b", "c"]) == [b"1", None, b"3"]


async def test_redis_entries_expire(redis_url: str):
    from bast.cache.redis_store import RedisStore

    store = RedisStore(redis_url, prefix=PREFIX, timeout=5.0)
    try:
        await store.set("a", b"1", ttl=0.05)
        await store.incr("n", 1, ttl=0.05)
        await asyncio.sleep(0.15)
        assert await store.get_many(["a", "n"]) == [None, None]
    finally:
        await store.close()


async def test_redis_clear_touches_only_its_prefix(redis_url: str):
    from bast.cache.redis_store import RedisStore

    mine = RedisStore(redis_url, prefix=f"{PREFIX}mine:", timeout=5.0)
    other = RedisStore(redis_url, prefix=f"{PREFIX}other:", timeout=5.0)
    try:
        await mine.set("a", b"1", ttl=60)
        await other.set("a", b"2", ttl=60)
        await mine.clear()
        assert await mine.get_many(["a"]) == [None]
        assert await other.get_many(["a"]) == [b"2"]
    finally:
        await mine.close()
        await other.close()


async def test_unreachable_redis_raises_store_unavailable():
    from bast.cache.redis_store import RedisStore

    store = RedisStore("redis://127.0.0.1:1/0", prefix=PREFIX, timeout=0.2)
    try:
        for call in (
            store.get_many(["a"]),
            store.set("a", b"1", ttl=1),
            store.add("a", b"1", ttl=1),
            store.delete(["a"]),
            store.incr("a", 1, ttl=1),
        ):
            with pytest.raises(StoreUnavailable):
                await call
    finally:
        await store.close()


async def test_after_a_failure_redis_is_skipped_for_a_moment():
    """A hung or down Redis costs one timeout, not one per call: for `retry_after` seconds after a failure the
    store refuses at once, without a round trip."""
    from bast.cache.redis_store import RedisStore

    clock = Clock()
    store = RedisStore("redis://127.0.0.1:1/0", prefix=PREFIX, timeout=0.2, retry_after=1.0, clock=clock)
    calls = 0
    real = store._redis.mget  # pyright: ignore[reportPrivateUsage]

    async def counting(*args: object) -> object:
        nonlocal calls
        calls += 1
        return await real(*args)

    store._redis.mget = counting  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
    try:
        with pytest.raises(StoreUnavailable):
            await store.get_many(["a"])
        with pytest.raises(StoreUnavailable):
            await store.get_many(["a"])
        assert calls == 1
        clock.now += 1.1
        with pytest.raises(StoreUnavailable):
            await store.get_many(["a"])
        assert calls == 2
    finally:
        await store.close()
