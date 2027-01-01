"""Delivery at scale: subscribers are found by channel (no scan of every connection), a publication nobody
here subscribes to is skipped before it queues, record re-reads run concurrently with a cut-off per receiver
group (a slow group never costs the others their push), and periodic re-checks are spread out and bounded."""

import asyncio
import random
from typing import Any

import pytest

from bast.testing import TestClient
from tests.realtime.test_push import _member, _order


def _runtime(client: TestClient) -> Any:
    runtime = client.app._hooks.realtime  # pyright: ignore[reportPrivateUsage]
    assert runtime is not None
    return runtime


async def test_subscribers_are_indexed_by_channel(client: TestClient) -> None:
    owner = await client.users.create(org="Acme")
    runtime = _runtime(client)
    async with client.as_user(owner).websocket() as ws:
        await ws.subscribe("alerts")
        (connection,) = runtime.hub.connections()
        assert runtime.hub.subscribers("alerts") == {connection}
        await ws.unsubscribe("alerts")
        assert runtime.hub.subscribers("alerts") == set()
        await ws.subscribe("alerts")
    async with asyncio.timeout(3):
        while runtime.hub.subscribers("alerts"):  # closing forgets its subscriptions
            await asyncio.sleep(0.01)


async def test_a_publication_with_no_local_subscriber_is_not_queued(client: TestClient) -> None:
    runtime = _runtime(client)
    await runtime.receive({"kind": "topic", "organization": None, "channel": "lobby", "event": "e", "data": 1})
    assert runtime._inbox.qsize() == 0 and runtime._worker is None  # pyright: ignore[reportPrivateUsage]


async def test_a_slow_receiver_group_does_not_hold_up_the_others(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from bast.realtime import runtime as runtime_module

    owner = await client.users.create(org="Acme")
    other = await _member(client, owner, role="owner")
    order = await _order(client, owner)
    runtime = _runtime(client)
    original = runtime._read_as  # pyright: ignore[reportPrivateUsage]
    never = asyncio.Event()

    async def read_as(spec: Any, actor: Any, org: Any, record_id: int) -> Any:
        if actor.id == str(owner.id):
            await never.wait()  # this group's re-read hangs
        return await original(spec, actor, org, record_id)

    monkeypatch.setattr(runtime, "_read_as", read_as)
    monkeypatch.setattr(runtime_module, "_GROUP_TIMEOUT", 0.5)
    async with client.as_user(owner).websocket() as slow, client.as_user(other).websocket() as quick:
        await slow.subscribe(f"orders.{order}")
        await quick.subscribe(f"orders.{order}")
        await client.as_user(other).call("touch", {"order_id": order})
        assert (await quick.next_message())["event"] == "touched"
        await slow.no_message(wait=1.0)
        async with asyncio.timeout(3):
            while "delivered to 1 of 2" not in caplog.text:
                await asyncio.sleep(0.05)
        assert f"orders.{order}" in caplog.text


async def test_one_publication_has_a_deadline_across_its_groups(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from bast.realtime import runtime as runtime_module

    owner = await client.users.create(org="Acme")
    other = await _member(client, owner, role="owner")
    order = await _order(client, owner)
    runtime = _runtime(client)
    original = runtime._read_as  # pyright: ignore[reportPrivateUsage]
    never = asyncio.Event()

    async def read_as(spec: Any, actor: Any, org: Any, record_id: int) -> Any:
        if actor.id == str(owner.id):
            await never.wait()  # a stalled database: each group would wait its whole cut-off
        return await original(spec, actor, org, record_id)

    monkeypatch.setattr(runtime, "_read_as", read_as)
    monkeypatch.setattr(runtime_module, "_GROUP_TIMEOUT", 3600.0)
    monkeypatch.setattr(runtime_module, "_PUBLICATION_DEADLINE", 0.5)
    async with client.as_user(owner).websocket() as slow, client.as_user(other).websocket() as quick:
        await slow.subscribe(f"orders.{order}")
        await quick.subscribe(f"orders.{order}")
        await client.as_user(other).call("touch", {"order_id": order})
        assert (await quick.next_message())["event"] == "touched"
        async with asyncio.timeout(5):  # the publication is given up at its deadline, not at the group's
            while "delivered to 1 of 2" not in caplog.text:
                await asyncio.sleep(0.05)
        await quick.subscribe("alerts")
        await client.as_user(other).call("announce", {"text": "next"})
        assert (await quick.next_message())["event"] == "published"  # the worker moved on


async def test_receiver_groups_are_re_read_concurrently(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = await client.users.create(org="Acme")
    other = await _member(client, owner, role="owner")
    order = await _order(client, owner)
    runtime = _runtime(client)
    original = runtime._read_as  # pyright: ignore[reportPrivateUsage]
    both = asyncio.Barrier(2)

    async def read_as(*args: Any) -> Any:
        async with asyncio.timeout(3):
            await both.wait()  # passes only when both groups are being re-read at once
        return await original(*args)

    monkeypatch.setattr(runtime, "_read_as", read_as)
    async with client.as_user(owner).websocket() as first, client.as_user(other).websocket() as second:
        await first.subscribe(f"orders.{order}")
        await second.subscribe(f"orders.{order}")
        await client.as_user(owner).call("touch", {"order_id": order})
        assert (await first.next_message())["event"] == "touched"
        assert (await second.next_message())["event"] == "touched"


def test_periodic_re_checks_are_spread_out() -> None:
    from bast.realtime.connection import recheck_delays

    delays = recheck_delays(30.0, random.Random(7))
    first = [next(recheck_delays(30.0, random.Random(seed))) for seed in range(50)]
    assert all(15.0 <= delay <= 30.0 for delay in first) and len(set(first)) > 40  # a random start, not straight after auth
    next(delays)
    later = [next(delays) for _ in range(50)]
    assert all(27.0 <= delay <= 33.0 for delay in later) and len(set(later)) > 40  # then the interval, ±10 %


async def test_re_checks_run_a_bounded_number_at_a_time(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = await client.users.create(org="Acme")
    runtime = _runtime(client)
    runtime.credential_slots = asyncio.Semaphore(1)
    original = runtime.resolve
    running, most = 0, 0

    async def resolve(*args: Any, **kwargs: Any) -> object:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.05)
        running -= 1
        return await original(*args, **kwargs)

    async with client.as_user(owner).websocket(), client.as_user(owner).websocket(), client.as_user(owner).websocket():
        monkeypatch.setattr(runtime, "resolve", resolve)
        connections = runtime.hub.connections()
        for connection in connections:
            connection.recheck_soon(force=True)
        await asyncio.gather(*(connection._rechecking for connection in connections))  # pyright: ignore[reportPrivateUsage]
    assert most == 1
