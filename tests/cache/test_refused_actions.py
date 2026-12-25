"""An action whose results are not stored never makes identical calls wait for each other (17tnw2bwg0h): once one was
not stored, its later calls run side by side, until a result is stored again."""

import asyncio
from typing import Any

import pytest

from bast.cache.runtime import CacheRuntime, Where
from tests.cache.conftest import MakeRuntime
from tests.cache.test_api import DownStore

ACTION = "rows.list"


class Calls:
    """An action's calls: each waits until `together` of them are running at once, then gives `payload`."""

    def __init__(self, payload: bytes | None, together: int = 1) -> None:
        self.payload = payload
        self.runs = 0
        self.barrier = asyncio.Barrier(together)

    async def __call__(self) -> tuple[bytes | None, Any]:
        self.runs += 1
        async with asyncio.timeout(2):
            await self.barrier.wait()
        await asyncio.sleep(0.02)  # so a call that does not wait for this one is seen running beside it
        return self.payload, b"result"


async def call(runtime: CacheRuntime, calls: Calls, action: str = ACTION) -> Any:
    name, store = runtime.store(None)
    where = Where(name, store, "o:1:", "1")
    return await runtime.remember(where, f"o:1:r:{action}", [], 60, calls, lambda payload: payload, action=action)


@pytest.mark.parametrize("payload", [None, b"x" * 50], ids=["refused", "too large"])
async def test_two_identical_calls_overlap_once_a_result_was_not_stored(install: MakeRuntime, payload: bytes | None) -> None:
    runtime = install(max_value_bytes=10)
    await call(runtime, Calls(payload))
    overlapping = Calls(payload, together=2)
    assert await asyncio.gather(call(runtime, overlapping), call(runtime, overlapping)) == [b"result"] * 2
    assert overlapping.runs == 2


@pytest.mark.parametrize("store_kind", ["redis"], indirect=True)
async def test_two_processes_overlap_once_each_saw_a_result_not_stored(install: MakeRuntime) -> None:
    first, second = install(), install()
    for runtime in (first, second):
        await call(runtime, Calls(None))
    overlapping = Calls(None, together=2)
    assert await asyncio.gather(call(first, overlapping), call(second, overlapping)) == [b"result"] * 2


async def test_a_stored_result_makes_identical_calls_share_one_run_again(install: MakeRuntime) -> None:
    runtime = install()
    await call(runtime, Calls(None))
    await call(runtime, Calls(b"stored"))
    assert await call(runtime, Calls(b"other")) == b"stored"  # a hit, of a refused action as of any other
    await runtime.clear_all()

    slow = Calls(b"slow")

    async def one() -> Any:
        return await call(runtime, slow)

    await asyncio.gather(one(), one(), one())
    assert slow.runs == 1


async def test_one_actions_refusal_leaves_the_others_alone(install: MakeRuntime) -> None:
    runtime = install()
    await call(runtime, Calls(None))
    other = Calls(b"stored")
    await asyncio.gather(call(runtime, other, "other"), call(runtime, other, "other"))
    assert other.runs == 1


async def test_a_store_that_is_down_refuses_nothing(install: MakeRuntime) -> None:
    runtime = install()
    working = runtime.stores
    runtime.stores = {"main": DownStore()}  # pyright: ignore[reportAttributeAccessIssue]
    await call(runtime, Calls(b"stored"))
    runtime.stores = working
    calls = Calls(b"stored")
    await asyncio.gather(call(runtime, calls), call(runtime, calls))
    assert calls.runs == 1


class ReadOnlyStore(DownStore):
    """Reads and locks as an empty store; every write fails."""

    async def get_many(self, keys: Any) -> Any:
        return [None for _ in keys]

    async def add(self, *args: Any, **options: Any) -> bool:
        return True


async def test_a_store_that_cannot_write_refuses_nothing(install: MakeRuntime) -> None:
    runtime = install()
    working = runtime.stores
    runtime.stores = {"main": ReadOnlyStore()}  # pyright: ignore[reportAttributeAccessIssue]
    first = Calls(b"stored")
    await call(runtime, first)
    assert first.runs == 1
    runtime.stores = working
    calls = Calls(b"stored")
    await asyncio.gather(call(runtime, calls), call(runtime, calls))
    assert calls.runs == 1
