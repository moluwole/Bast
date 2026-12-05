"""The Redis store against a real Redis/Valkey (`TEST_REDIS_URL`); it must match the memory store."""

import asyncio
from collections.abc import AsyncIterator

import pytest
import redis.asyncio as aioredis

from bast.rate_limits.redis_store import RedisStore
from bast.rate_limits.store import Hit, StoreUnavailable
from tests.conftest import REDIS_PREFIX

PREFIX = f"{REDIS_PREFIX}rl:"


@pytest.fixture
async def store(redis_url: str) -> AsyncIterator[RedisStore]:
    s = RedisStore(redis_url, prefix=PREFIX)
    yield s
    await s.close()


async def test_burst_then_refusal(store: RedisStore):
    hit = Hit("k", 1.0, 2.0)  # a burst of 3, then one per second
    for _ in range(3):
        assert (await store.hit([hit])).allowed
    decision = await store.hit([hit])
    assert not decision.allowed
    assert 0 < decision.retry_after <= 1.0
    assert decision.refused == 0


async def test_allowed_decision_has_no_wait_and_no_refusal(store: RedisStore):
    decision = await store.hit([Hit("k", 1.0, 0.0)])
    assert (decision.allowed, decision.retry_after, decision.refused) == (True, 0.0, None)


async def test_refused_hit_consumes_nothing(store: RedisStore):
    ip, email = Hit("ip", 3600.0, 3600.0), Hit("email", 3600.0, 0.0)
    assert (await store.hit([ip, email])).allowed  # ip has room for two, email for one
    decision = await store.hit([ip, email])
    assert not decision.allowed
    assert decision.refused == 1
    assert (await store.hit([ip])).allowed  # the refused call did not charge ip
    assert not (await store.hit([ip])).allowed  # ... so only its two charges are spent


async def test_largest_wait_reported(store: RedisStore):
    short, long_ = Hit("short", 100.0, 0.0), Hit("long", 1000.0, 0.0)
    assert (await store.hit([short, long_])).allowed
    decision = await store.hit([short, long_])
    assert decision.refused == 1
    assert 900 < decision.retry_after <= 1000
    assert (await store.hit([long_, short])).refused == 0


async def test_repeated_key_in_one_batch_sees_its_own_charge(store: RedisStore):
    hit = Hit("k", 3600.0, 0.0)
    decision = await store.hit([hit, hit])
    assert not decision.allowed
    assert decision.refused == 1
    assert (await store.hit([hit])).allowed  # the refused batch charged nothing


async def test_keys_independent(store: RedisStore):
    assert (await store.hit([Hit("a", 3600.0, 0.0)])).allowed
    assert not (await store.hit([Hit("a", 3600.0, 0.0)])).allowed
    assert (await store.hit([Hit("b", 3600.0, 0.0)])).allowed


async def test_key_expires_with_its_tat(store: RedisStore, redis_url: str):
    await store.hit([Hit("ttl", 10.0, 20.0)])
    await store.hit([Hit("ttl", 10.0, 20.0)])
    client = aioredis.from_url(redis_url)
    try:
        ttl = await client.pttl(f"{PREFIX}ttl")
    finally:
        await client.aclose()
    assert 0 < ttl <= 30_000  # interval + tolerance


async def test_first_refusal_once_per_ttl(store: RedisStore):
    assert await store.first_refusal("k", 60)
    assert not await store.first_refusal("k", 60)
    assert await store.first_refusal("other", 60)


async def test_noscript_reloads(store: RedisStore, redis_url: str):
    assert (await store.hit([Hit("k", 3600.0, 3600.0)])).allowed
    client = aioredis.from_url(redis_url)
    try:
        await client.script_flush()
    finally:
        await client.aclose()
    assert (await store.hit([Hit("k", 3600.0, 3600.0)])).allowed
    assert not (await store.hit([Hit("k", 3600.0, 3600.0)])).allowed


async def test_concurrent_hits_are_atomic(store: RedisStore):
    hit = Hit("k", 3600.0, 4 * 3600.0)  # room for exactly five
    results = await asyncio.gather(*(store.hit([hit]) for _ in range(20)))
    assert sum(r.allowed for r in results) == 5


async def test_unreachable_raises_store_unavailable():
    s = RedisStore("redis://127.0.0.1:1", timeout=0.2)
    try:
        with pytest.raises(StoreUnavailable):
            await s.hit([Hit("k", 1.0, 0.0)])
        with pytest.raises(StoreUnavailable):
            await s.first_refusal("k", 1.0)
    finally:
        await s.close()


async def test_out_of_range_tat_is_refused_before_any_write(store: RedisStore, redis_url: str):
    # A TAT too large for a Redis expiry must fail whole: no key, and above all no key without a TTL.
    with pytest.raises(StoreUnavailable):
        await store.hit([Hit("ok", 10.0, 0.0), Hit("big", 1e16, 0.0)])
    client = aioredis.from_url(redis_url)
    try:
        assert await client.exists(f"{PREFIX}ok", f"{PREFIX}big") == 0
    finally:
        await client.aclose()


async def test_sub_microsecond_interval_still_limits(store: RedisStore):
    # Within one script the clock is fixed, so a floored 1 µs interval refuses the key's second charge;
    # an interval rounded down to 0 would let any number through.
    tiny = Hit("tiny", 1e-7, 0.0)
    decision = await store.hit([tiny, tiny])
    assert not decision.allowed
    assert decision.refused == 1
