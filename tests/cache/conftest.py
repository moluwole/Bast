"""A cache runtime installed for a test, on the memory store or on Redis (`TEST_REDIS_URL`), with the
`organizations` feature on so contexts may act in an organization (no database: contexts have no session)."""

from collections.abc import AsyncIterator, Callable

import pytest

from bast import hooks
from bast.cache.runtime import CacheRuntime
from bast.cache.store import MemoryStore, Store
from tests.conftest import REDIS_PREFIX

PREFIX = f"{REDIS_PREFIX}cache:"

type MakeRuntime = Callable[..., CacheRuntime]


@pytest.fixture(params=["memory", "redis"])
def store_kind(request: pytest.FixtureRequest) -> str:
    if request.param == "redis":
        request.getfixturevalue("redis_url")  # skips without TEST_REDIS_URL
    return str(request.param)


def make_store(kind: str, prefix: str = PREFIX) -> Store:
    if kind == "memory":
        return MemoryStore()
    import os

    from bast.cache.redis_store import RedisStore

    # A generous timeout: these tests are about behaviour, and a loaded CI machine must not turn them into misses.
    return RedisStore(os.environ["TEST_REDIS_URL"], prefix=prefix, timeout=5.0)


@pytest.fixture
async def install(store_kind: str) -> AsyncIterator[MakeRuntime]:
    """`install(**options)`: build a CacheRuntime on a fresh default store (and an `other` store) and install
    it as the process's cache hook; every store is closed afterwards."""
    made: list[CacheRuntime] = []

    def build(**options: object) -> CacheRuntime:
        stores = options.pop("stores", None) or {"main": make_store(store_kind), "other": make_store(store_kind, f"{PREFIX}other:")}
        runtime = CacheRuntime(stores=stores, default="main", **options)  # pyright: ignore[reportArgumentType]
        hooks.install(hooks.Hooks(features=frozenset({"organizations", "cache"}), cache=runtime))
        made.append(runtime)
        return runtime

    try:
        yield build
    finally:
        for runtime in made:
            await runtime.clear_all()
            await runtime.close()


@pytest.fixture
async def runtime(install: MakeRuntime) -> CacheRuntime:
    return install()
