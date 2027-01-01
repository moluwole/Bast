"""GCRA arithmetic and the in-memory store, driven by a fake clock."""

import pytest

from bast.rate_limits.gcra import gcra
from bast.rate_limits.store import Decision, Hit, MemoryStore, Store, StoreUnavailable


@pytest.fixture
def now() -> list[float]:
    return [0.0]


@pytest.fixture
def store(now: list[float]) -> MemoryStore:
    return MemoryStore(clock=lambda: now[0])


async def test_burst_then_spacing(store: MemoryStore, now: list[float]):
    hit = Hit("k", 6.0, 54.0)  # 10/minute
    for _ in range(10):
        assert (await store.hit([hit])).allowed
    decision = await store.hit([hit])
    assert not decision.allowed
    assert decision.retry_after == pytest.approx(6.0)
    assert decision.refused == 0
    now[0] = 6.0
    assert (await store.hit([hit])).allowed


async def test_allowed_decision_has_no_wait_and_no_refusal(store: MemoryStore):
    decision = await store.hit([Hit("k", 1.0, 0.0)])
    assert (decision.allowed, decision.retry_after, decision.refused) == (True, 0.0, None)


async def test_refused_hit_consumes_nothing(store: MemoryStore, now: list[float]):
    ip, email = Hit("ip", 1.0, 0.0), Hit("email", 100.0, 0.0)
    assert (await store.hit([ip, email])).allowed
    now[0] = 1.0
    assert not (await store.hit([ip, email])).allowed  # email refuses
    assert (await store.hit([ip])).allowed  # ip was not consumed by the refused call


async def test_largest_wait_reported(store: MemoryStore):
    short, long_ = Hit("short", 10.0, 0.0), Hit("long", 100.0, 0.0)
    assert (await store.hit([short, long_])).allowed
    decision = await store.hit([short, long_])
    assert not decision.allowed
    assert decision.refused == 1
    assert decision.retry_after == pytest.approx(100.0)
    # Order must not matter: the index points into the list as given.
    decision = await store.hit([long_, short])
    assert decision.refused == 0


async def test_keys_independent_and_expire(store: MemoryStore, now: list[float]):
    assert (await store.hit([Hit("a", 10.0, 0.0)])).allowed
    assert not (await store.hit([Hit("a", 10.0, 0.0)])).allowed
    assert (await store.hit([Hit("b", 10.0, 0.0)])).allowed  # a's state does not touch b
    now[0] = 11.0
    # Enough traffic on another key to trigger the lazy sweep.
    for _ in range(MemoryStore.SWEEP_EVERY):
        await store.hit([Hit("c", 0.001, 1e9)])
    assert set(store._entries) == {"c"}  # pyright: ignore[reportPrivateUsage]
    assert (await store.hit([Hit("a", 10.0, 0.0)])).allowed  # gone is the same as never seen


async def test_first_refusal_once_per_ttl(store: MemoryStore, now: list[float]):
    assert await store.first_refusal("k", 60)
    assert not await store.first_refusal("k", 60)
    now[0] = 61
    assert await store.first_refusal("k", 60)


async def test_close_is_harmless_and_store_satisfies_protocol(store: MemoryStore):
    s: Store = store
    await s.close()
    assert issubclass(StoreUnavailable, Exception)


def test_gcra_pure_cases():
    # No history: allowed, TAT starts from now.
    assert gcra(None, 10.0, 5.0, 0.0) == (True, 15.0, 0.0)
    # TAT in the past is the same as no history.
    assert gcra(3.0, 10.0, 5.0, 0.0) == (True, 15.0, 0.0)
    # Exactly at tolerance is allowed.
    assert gcra(14.0, 10.0, 5.0, 4.0) == (True, 19.0, 0.0)
    # Over tolerance is refused, TAT unchanged, wait is the overshoot.
    allowed, new_tat, retry_after = gcra(15.0, 10.0, 5.0, 4.0)
    assert (allowed, new_tat) == (False, 15.0)
    assert retry_after == pytest.approx(1.0)


async def test_raised_when_any_refusing_hit_raises(store: MemoryStore):
    # The pass limit has the longest wait, but a raise limit refuses too: the call must still be refused.
    raises, passes = Hit("raise", 10.0, 0.0), Hit("pass", 100.0, 0.0, passes=True)
    assert (await store.hit([raises, passes])).allowed
    decision = await store.hit([raises, passes])
    assert not decision.allowed
    assert decision.raised
    assert decision.refused == 1
    assert decision.retry_after == pytest.approx(100.0)


async def test_not_raised_when_only_pass_hits_refuse(store: MemoryStore):
    room, passes = Hit("room", 10.0, 10.0), Hit("pass", 100.0, 0.0, passes=True)
    assert (await store.hit([room, passes])).allowed
    decision = await store.hit([room, passes])
    assert not decision.allowed
    assert not decision.raised
    assert decision.refused == 1


def test_decision_defaults_to_raised():
    # A store written before `raised` existed builds a refusal positionally: it must still refuse.
    assert Decision(False, 5.0, 0).raised
