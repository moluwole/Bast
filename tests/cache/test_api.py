"""The `cache` API: scoped keys (organization by default, caller, across organizations), JSON values,
TTLs, tags, increments, named stores, and an unreachable store answering as a miss."""

import asyncio
import logging
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel, SecretStr

from bast import hooks
from bast._context import Actor, context, system
from bast.cache import cache
from bast.cache.runtime import CacheRuntime
from bast.cache.store import StoreUnavailable
from bast.errors import ConfigurationError, MissingContextError
from tests.cache.conftest import MakeRuntime

SEED = system("test")
ADA = Actor(type="user", id="1", roles=frozenset({"member"}))
BOB = Actor(type="user", id="2", roles=frozenset({"member"}))


def in_org(org: int | None, actor: Actor = SEED) -> Any:
    return context(actor=actor, org=org)


async def test_set_get_delete_round_trip(runtime: CacheRuntime):
    async with in_org(1):
        assert await cache.get("k") is None
        assert await cache.set("k", {"n": 1, "d": Decimal("1.50")}, ttl=60) is True
        assert await cache.get("k") == {"n": 1, "d": "1.50"}
        assert await cache.delete("k") is True
        assert await cache.get("k") is None


async def test_outside_a_context_only_across_organizations_works(runtime: CacheRuntime):
    with pytest.raises(MissingContextError):
        await cache.get("k")
    with pytest.raises(MissingContextError):
        await cache.for_caller().get("k")
    assert await cache.across_organizations().set("k", 1, ttl=60)
    assert await cache.across_organizations().get("k") == 1


async def test_one_organization_never_reads_another_organizations_value(runtime: CacheRuntime):
    async with in_org(1):
        await cache.set("report", "org one's", ttl=60)
        await cache.increment("hits", ttl=60)
        await cache.for_caller().set("report", "ada in one", ttl=60)
    async with in_org(2):
        assert await cache.get("report") is None
        assert await cache.increment("hits", ttl=60) == 1  # its own counter
        assert await cache.for_caller().get("report") is None
        assert await cache.remember("report", lambda: "org two's", ttl=60) == "org two's"
    async with in_org(None):
        assert await cache.get("report") is None
    async with in_org(1):
        assert await cache.get("report") == "org one's"


async def test_deleting_in_one_organization_leaves_the_others(runtime: CacheRuntime):
    async with in_org(1):
        await cache.set("k", 1, ttl=60)
    async with in_org(2):
        assert await cache.delete("k") is False
    async with in_org(1):
        assert await cache.get("k") == 1


async def test_for_caller_keeps_each_caller_apart(runtime: CacheRuntime):
    async with in_org(1, ADA):
        await cache.for_caller().set("prefs", "ada's", ttl=60)
        assert await cache.get("prefs") is None  # the organization's scope is another one
    async with in_org(1, BOB):
        assert await cache.for_caller().get("prefs") is None
    async with in_org(1, ADA):
        assert await cache.for_caller().get("prefs") == "ada's"


async def test_for_caller_changes_with_the_callers_roles(runtime: CacheRuntime):
    async with in_org(1, ADA):
        await cache.for_caller().set("view", "member view", ttl=60)
    promoted = Actor(type="user", id="1", roles=frozenset({"member", "admin"}))
    async with in_org(1, promoted):
        assert await cache.for_caller().get("view") is None


async def test_an_actor_id_cannot_spell_another_callers_key(runtime: CacheRuntime):
    sneaky = Actor(type="user", id="1:x", roles=frozenset())
    async with in_org(1, Actor(type="user", id="1", roles=frozenset())):
        await cache.for_caller().set("x:k", "secret", ttl=60)
    async with in_org(1, sneaky):
        assert await cache.for_caller().get("k") is None


async def test_a_key_cannot_reach_another_scope(runtime: CacheRuntime):
    """Scope segments are fixed and come first, so no user key spells another scope's key."""
    async with in_org(1, ADA):
        await cache.for_caller().set("k", "caller", ttl=60)
        await cache.set("k", "org", ttl=60)
    await cache.across_organizations().set("k", "global", ttl=60)
    async with in_org(1, ADA):
        assert await cache.get("k") == "org"
        assert await cache.for_caller().get("k") == "caller"
        assert await cache.across_organizations().get("k") == "global"
        for spelled in ("c:k", "g:k", "o:1:k:k", "k:k"):
            assert await cache.get(spelled) is None


async def test_across_organizations_is_shared(runtime: CacheRuntime):
    async with in_org(1):
        await cache.across_organizations().set("rates", {"usd": 1}, ttl=60)
    async with in_org(2):
        assert await cache.across_organizations().get("rates") == {"usd": 1}
        assert await cache.get("rates") is None


async def test_values_are_json_a_pydantic_model_comes_back_as_a_dict(runtime: CacheRuntime):
    class Point(BaseModel):
        x: int
        y: int

    async with in_org(1):
        await cache.set("p", Point(x=1, y=2), ttl=60)
        assert await cache.get("p") == {"x": 1, "y": 2}
        await cache.set("t", (1, 2), ttl=60)
        assert await cache.get("t") == [1, 2]


async def test_secrets_are_never_stored(runtime: CacheRuntime):
    async with in_org(1):
        with pytest.raises(TypeError):
            await cache.set("s", SecretStr("hunter2"), ttl=60)
        with pytest.raises(TypeError):
            await cache.set("s", {"nested": [SecretStr("hunter2")]}, ttl=60)
        with pytest.raises(TypeError):
            await cache.remember("s", lambda: SecretStr("hunter2"), ttl=60)
        assert await cache.get("s") is None


async def test_ttl_is_required_and_positive(runtime: CacheRuntime):
    async with in_org(1):
        for bad in (0, -1, float("nan"), float("inf")):
            with pytest.raises(ValueError):
                await cache.set("k", 1, ttl=bad)
        with pytest.raises(TypeError):
            await cache.set("k", 1)  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]


async def test_keys_must_be_short_non_empty_strings(runtime: CacheRuntime):
    async with in_org(1):
        for bad in ("", "x" * 513):
            with pytest.raises(ValueError):
                await cache.get(bad)
        with pytest.raises(TypeError):
            await cache.get(1)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


async def test_values_over_the_size_cap_are_not_stored(install: MakeRuntime, caplog: pytest.LogCaptureFixture):
    install(max_value_bytes=100)
    async with in_org(1):
        with caplog.at_level(logging.WARNING, logger="bast.cache"):
            assert await cache.set("big", "x" * 200, ttl=60) is False
        assert await cache.get("big") is None
        assert await cache.remember("big", lambda: "y" * 200, ttl=60) == "y" * 200
        assert await cache.get("big") is None
    assert "not cached" in caplog.text
    assert "x" * 20 not in caplog.text and "big" not in caplog.text  # neither the value nor the key


async def test_entries_expire(runtime: CacheRuntime):
    async with in_org(1):
        await cache.set("k", 1, ttl=0.05)
        await asyncio.sleep(0.12)
        assert await cache.get("k") is None


async def test_increment(runtime: CacheRuntime):
    async with in_org(1):
        assert await cache.increment("n", ttl=60) == 1
        assert await cache.increment("n", by=4, ttl=60) == 5
        assert await cache.get("n") == 5
        await cache.set("v", "text", ttl=60)
        with pytest.raises(TypeError):
            await cache.increment("v", ttl=60)


async def test_increment_is_atomic_under_concurrency(runtime: CacheRuntime):
    async with in_org(1):
        await asyncio.gather(*(cache.increment("n", ttl=60) for _ in range(50)))
        assert await cache.get("n") == 50


async def test_remember_computes_once_and_returns_what_get_returns(runtime: CacheRuntime):
    calls = 0

    async def compute() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"total": Decimal("2.5"), "items": (1, 2)}

    async with in_org(1):
        first = await cache.remember("stats", compute, ttl=60)
        second = await cache.remember("stats", compute, ttl=60)
    assert first == second == {"total": "2.5", "items": [1, 2]}
    assert calls == 1


async def test_remember_accepts_a_plain_function(runtime: CacheRuntime):
    async with in_org(1):
        assert await cache.remember("k", lambda: 3, ttl=60) == 3
        assert await cache.get("k") == 3


async def test_named_stores_are_separate(runtime: CacheRuntime):
    async with in_org(1):
        await cache.set("k", "main", ttl=60)
        assert await cache.store("other").get("k") is None
        await cache.store("other").set("k", "other", ttl=60)
        assert await cache.get("k") == "main"
        assert await cache.store("other").get("k") == "other"
        assert await cache.store("main").get("k") == "main"
        with pytest.raises(ConfigurationError):
            await cache.store("nope").get("k")


async def test_views_compose(runtime: CacheRuntime):
    async with in_org(1, ADA):
        await cache.store("other").for_caller().set("k", 1, ttl=60)
        assert await cache.for_caller().store("other").get("k") == 1
        assert await cache.store("other").get("k") is None


async def test_without_the_feature_the_cache_is_a_configuration_error():
    hooks.install(hooks.Hooks(features=frozenset({"organizations"})))
    async with in_org(1):
        with pytest.raises(ConfigurationError, match="'cache' feature"):
            await cache.get("k")


# --- tags -----------------------------------------------------------------------------------------------


async def test_invalidating_a_tag_drops_its_entries(runtime: CacheRuntime):
    async with in_org(1):
        await cache.set("a", 1, ttl=60, tags=("orders",))
        await cache.set("b", 2, ttl=60, tags=("orders", "customers"))
        await cache.set("c", 3, ttl=60, tags=("customers",))
        await cache.set("d", 4, ttl=60)
        assert await cache.invalidate("orders") is True
        assert [await cache.get(k) for k in "abcd"] == [None, None, 3, 4]
        await cache.set("a", 5, ttl=60, tags=("orders",))  # cached again after the invalidation
        assert await cache.get("a") == 5


async def test_invalidating_in_one_organization_leaves_the_others(runtime: CacheRuntime):
    for org in (1, 2):
        async with in_org(org):
            await cache.set("a", org, ttl=60, tags=("orders",))
    async with in_org(1):
        await cache.invalidate("orders")
        assert await cache.get("a") is None
    async with in_org(2):
        assert await cache.get("a") == 2


async def test_invalidating_across_organizations_drops_every_organizations_entries(runtime: CacheRuntime):
    for org in (1, 2):
        async with in_org(org):
            await cache.set("a", org, ttl=60, tags=("orders",))
            await cache.for_caller().set("a", org, ttl=60, tags=("orders",))
    await cache.across_organizations().set("a", 0, ttl=60, tags=("orders",))
    await cache.across_organizations().invalidate("orders")
    for org in (1, 2):
        async with in_org(org):
            assert await cache.get("a") is None
            assert await cache.for_caller().get("a") is None
    assert await cache.across_organizations().get("a") is None


async def test_an_organizations_invalidation_drops_entries_across_organizations_with_that_tag(runtime: CacheRuntime):
    """An entry shared by every organization and tagged `orders` may hold any organization's orders: a write
    (or invalidation) of `orders` in any one organization drops it. The other organizations' entries stay."""
    across = cache.across_organizations()
    await across.set("totals", 10, ttl=60, tags=("orders",))
    await across.set("rates", 1, ttl=60, tags=("countries",))
    for org in (1, 2):
        async with in_org(org):
            await cache.set("mine", org, ttl=60, tags=("orders",))
    async with in_org(1):
        await cache.invalidate("orders")
        assert await cache.get("mine") is None
    async with in_org(2):
        assert await cache.get("mine") == 2
    assert await across.get("totals") is None
    assert await across.get("rates") == 1


async def test_a_committed_tenant_write_drops_entries_across_organizations_with_that_tag(runtime: CacheRuntime):
    across = cache.across_organizations()
    await across.remember("totals", lambda: 10, ttl=60, tags=("orders",))
    async with in_org(2):
        await cache.set("mine", 2, ttl=60, tags=("orders",))
    await runtime.invalidate_written([("1", "orders")])
    assert await across.get("totals") is None
    async with in_org(2):
        assert await cache.get("mine") == 2


async def test_set_stamps_its_tags_as_they_are_when_it_runs(runtime: CacheRuntime):
    """`set` cannot know when its value was computed: an invalidation between computing and `set` is not
    seen (the value is a hit until its TTL). `remember` reads the tags before computing, so it would miss."""
    async with in_org(1):
        computed = "stale"
        await cache.invalidate("orders")  # a write commits after the value was computed
        await cache.set("k", computed, ttl=60, tags=("orders",))
        assert await cache.get("k") == "stale"


async def test_a_lost_tag_token_never_revives_old_entries(runtime: CacheRuntime):
    """Tokens are random, so a tag key that is evicted (or flushed) and made again never matches an entry
    stamped before."""
    async with in_org(1):
        await cache.set("a", 1, ttl=60, tags=("orders",))
        store = runtime.stores["main"]
        await store.delete([key for key in await _tag_keys(runtime)])
        assert await cache.get("a") is None


async def _tag_keys(runtime: CacheRuntime) -> list[str]:
    return [runtime.tag_key("1", "orders"), runtime.tag_key(None, "orders")]


async def test_tags_may_name_models_by_their_plural(runtime: CacheRuntime):
    class FakeModel:
        class __bast__:  # noqa: N801  (stands in for a Model's metadata)
            plural = "orders"

    from bast.cache import runtime as runtime_module

    original = runtime_module.is_model_class
    runtime_module.is_model_class = lambda tp: tp is FakeModel  # type: ignore[assignment]
    try:
        async with in_org(1):
            await cache.set("a", 1, ttl=60, tags=(FakeModel,))  # pyright: ignore[reportArgumentType]
            await cache.invalidate("orders")
            assert await cache.get("a") is None
    finally:
        runtime_module.is_model_class = original


# --- an unreachable store ------------------------------------------------------------------------------


class DownStore:
    """A store whose every call fails as an unreachable Redis does."""

    calls = 0

    async def _fail(self, *args: object, **kwargs: object) -> Any:
        DownStore.calls += 1
        raise StoreUnavailable("ConnectionError")

    get_many = set = set_many = add = delete = delete_if = incr = clear = _fail

    async def close(self) -> None:
        return None


async def test_an_unreachable_store_is_a_logged_miss(install: MakeRuntime, caplog: pytest.LogCaptureFixture):
    install(stores={"main": DownStore()})
    computed = 0

    def compute() -> int:
        nonlocal computed
        computed += 1
        return 7

    with caplog.at_level(logging.WARNING, logger="bast.cache"):
        async with in_org(1):
            assert await cache.get("k") is None
            assert await cache.set("k", 1, ttl=60) is False
            assert await cache.delete("k") is False
            assert await cache.increment("n", ttl=60) is None
            assert await cache.invalidate("orders") is False
            assert await cache.remember("k", compute, ttl=60, tags=("orders",)) == 7
            assert await cache.remember("k", compute, ttl=60) == 7
    assert computed == 2
    records = [r for r in caplog.records if r.name == "bast.cache"]
    # Once a minute, not once per call: one for the reads and writes, one (at error) for the invalidation.
    assert [r.levelno for r in records] == [logging.WARNING, logging.ERROR]
    assert "could not be used" in records[0].getMessage()
    assert "did not take an invalidation" in records[1].getMessage()
