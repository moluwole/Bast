"""A store in trouble is a miss, never an error: Redis unreachable, or answering with an error reply (read-only
after a failover, out of memory, a command the ACL denies). Only a value that is not a counter, asked to
`increment`, is the caller's error. Skipped invalidations are logged at error, apart from the read misses."""

import logging
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from redis.exceptions import (
    ConnectionError as RedisConnectionError,
)
from redis.exceptions import (
    DataError,
    NoPermissionError,
    OutOfMemoryError,
    ReadOnlyError,
    ResponseError,
)

from bast import events, hooks
from bast._context import context, system
from bast.cache import cache
from bast.cache.redis_store import RedisStore
from bast.cache.runtime import CacheRuntime
from bast.cache.store import MemoryStore, StoreUnavailable

SEED = system("test")


class FailingRedis:
    """Stands in for the redis client: every command raises `error`."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    def pipeline(self, transaction: bool = True) -> "FailingRedis":
        return FailingPipeline(self.error)  # pyright: ignore[reportReturnType]

    def __getattr__(self, name: str) -> Callable[..., Awaitable[Any]]:
        async def fail(*args: object, **kwargs: object) -> Any:
            self.calls += 1
            raise self.error

        return fail


class FailingPipeline:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def set(self, *args: object, **kwargs: object) -> None:
        return None

    async def execute(self) -> None:
        raise self.error


def failing_store(error: Exception) -> RedisStore:
    store = RedisStore("redis://127.0.0.1:1/0", prefix="bast:test:cache:")
    store._redis = FailingRedis(error)  # pyright: ignore[reportAttributeAccessIssue, reportPrivateUsage]
    return store


def install(store: object) -> CacheRuntime:
    runtime = CacheRuntime(stores={"main": store}, default="main")  # pyright: ignore[reportArgumentType]
    hooks.install(hooks.Hooks(features=frozenset({"organizations", "cache"}), cache=runtime))
    return runtime


ERROR_REPLIES = [
    ReadOnlyError("You can't write against a read only replica."),
    OutOfMemoryError("command not allowed when used memory > 'maxmemory'."),
    NoPermissionError("this user has no permissions to run the 'set' command"),
    ResponseError("ERR invalid expire time in 'set' command"),
]


@pytest.mark.parametrize("error", ERROR_REPLIES, ids=lambda e: type(e).__name__)
async def test_an_error_reply_is_a_miss_on_every_operation(error: Exception):
    install(failing_store(error))
    async with context(actor=SEED, org=1):
        assert await cache.get("k") is None
        assert await cache.set("k", 1, ttl=60) is False
        assert await cache.set("k", 1, ttl=60, tags=("orders",)) is False
        assert await cache.delete("k") is False
        assert await cache.increment("n", ttl=60) is None
        assert await cache.remember("k", lambda: 5, ttl=60) == 5
        assert await cache.remember("k", lambda: 6, ttl=60, tags=("orders",)) == 6
        assert await cache.invalidate("orders") is False


@pytest.mark.parametrize("error", ERROR_REPLIES, ids=lambda e: type(e).__name__)
async def test_an_error_reply_never_fails_the_invalidation_after_a_commit(error: Exception):
    runtime = install(failing_store(error))
    await runtime.invalidate_written([("1", "orders"), (None, "countries")])


@pytest.mark.parametrize(
    "reply",
    [
        "WRONGTYPE Operation against a key holding the wrong kind of value",
        "ERR value is not an integer or out of range",
    ],
)
async def test_incrementing_a_value_that_is_not_a_counter_is_a_type_error(reply: str):
    install(failing_store(ResponseError(reply)))
    async with context(actor=SEED, org=1):
        with pytest.raises(TypeError, match="not a counter"):
            await cache.increment("n", ttl=60)


async def test_a_connection_failure_trips_the_breaker_and_a_bad_argument_does_not():
    down = failing_store(RedisConnectionError("refused"))
    with pytest.raises(StoreUnavailable):
        await down.get_many(["a"])
    with pytest.raises(StoreUnavailable):
        await down.get_many(["a"])
    assert down._redis.calls == 1  # pyright: ignore[reportAttributeAccessIssue, reportPrivateUsage, reportUnknownMemberType]

    refused = failing_store(DataError("bad argument"))
    for _ in range(2):
        with pytest.raises(StoreUnavailable):
            await refused.get_many(["a"])
    assert refused._redis.calls == 2  # pyright: ignore[reportAttributeAccessIssue, reportPrivateUsage, reportUnknownMemberType]


async def test_an_unreachable_redis_is_a_miss_on_every_operation():
    install(RedisStore("redis://127.0.0.1:1/0", prefix="bast:test:cache:", timeout=0.05))
    async with context(actor=SEED, org=1):
        assert await cache.get("k") is None
        assert await cache.set("k", 1, ttl=60, tags=("orders",)) is False
        assert await cache.delete("k") is False
        assert await cache.increment("n", ttl=60) is None
        assert await cache.remember("k", lambda: 5, ttl=60, tags=("orders",)) == 5
        assert await cache.invalidate("orders") is False


async def test_a_skipped_invalidation_is_logged_at_error_even_right_after_a_logged_miss(
    caplog: pytest.LogCaptureFixture,
):
    runtime = install(failing_store(ReadOnlyError("read only")))
    with caplog.at_level(logging.WARNING, logger="bast.cache"):
        async with context(actor=SEED, org=1):
            assert await cache.get("k") is None  # the miss is logged (warning)
        await runtime.invalidate_written([("1", "orders")])
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "invalidat" in errors[0].getMessage()
    assert "'main'" in errors[0].getMessage()


async def test_a_skipped_invalidation_is_logged_once_a_minute_per_store():
    runtime = install(failing_store(ReadOnlyError("read only")))
    logged: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            logged.append(record)

    handler = Keep(level=logging.ERROR)
    logging.getLogger("bast.cache").addHandler(handler)
    try:
        for _ in range(5):
            await runtime.invalidate_written([("1", "orders")])
    finally:
        logging.getLogger("bast.cache").removeHandler(handler)
    assert len(logged) == 1


async def test_any_store_failure_after_a_commit_is_logged_and_never_raised(caplog: pytest.LogCaptureFixture):
    class Broken(MemoryStore):
        async def set(self, key: str, value: bytes, *, ttl: float) -> None:
            raise RuntimeError("a bug in a store")

        async def set_many(self, items: Any, *, ttl: float) -> None:
            raise RuntimeError("a bug in a store")

    install(Broken())
    seen: list[str] = []
    stop = events.observe(lambda name, payload: seen.append(name))
    try:
        with caplog.at_level(logging.ERROR, logger="bast"):
            async with context(actor=SEED, org=1) as ctx:
                ctx.invalidates.add(("1", "orders"))
                ctx.emit("order.placed", {"id": 1})
    finally:
        stop()
    assert "a bug in a store" in caplog.text
    assert seen == ["order.placed"]  # the events still go out
