"""Process-wide bounds on the `/realtime` door's checks (17tnw2bt1ww): subscribe checks take a turn of
`Realtime.subscribe_slots` across every connection; credential re-resolves have turns of their own
(`credential_slots`), so subscription re-checks holding every `recheck_slots` turn never delay noticing a revoked
credential; and each bound (`Realtime.event_timeout`) covers the wait for a turn, not only the check."""

import asyncio
from contextlib import AsyncExitStack
from typing import Any

import pytest

from bast._context import context, system
from bast.realtime import CloseCode
from bast.testing import TestClient
from tests.realtime.conftest import ShopFactory


def _runtime(client: TestClient) -> Any:
    runtime = client.app._hooks.realtime  # pyright: ignore[reportPrivateUsage]
    assert runtime is not None
    return runtime


async def _membership(user: Any) -> Any:
    from bast.organizations.models import Membership

    async with context(actor=system("t"), org=None, label="t"):
        return (await Membership.where(user_id=user.id).get())[0]


async def test_subscribe_checks_never_exceed_the_bound_across_connections(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await client.users.create(org="Acme")
    runtime = _runtime(client)
    monkeypatch.setattr(runtime, "subscribe_slots", asyncio.Semaphore(2))
    original = runtime.check_subscribe
    release = asyncio.Event()
    running, most = 0, 0

    async def stalled(*args: Any) -> None:  # a subscribe check whose database is stalled
        nonlocal running, most
        running += 1
        most = max(most, running)
        try:
            await release.wait()
        finally:
            running -= 1
        await original(*args)

    monkeypatch.setattr(runtime, "check_subscribe", stalled)
    async with AsyncExitStack() as stack:
        sockets = [await stack.enter_async_context(client.as_user(owner).websocket()) for _ in range(4)]
        for number, ws in enumerate(sockets):
            await ws.send_json({"type": "subscribe", "id": f"s{number}", "channel": "lobby"})
        await asyncio.sleep(0.3)
        assert most == 2  # four connections subscribing at once: two checks run, the others wait their turn
        release.set()
        for ws in sockets:
            assert (await ws.receive_json(timeout=3))["type"] == "subscribed"
    assert most == 2


async def test_waiting_for_a_subscribe_turn_counts_against_the_bound(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await client.users.create(org="Acme")
    runtime = _runtime(client)
    slots = asyncio.Semaphore(1)
    await slots.acquire()  # every turn held by checks that never end
    monkeypatch.setattr(runtime, "subscribe_slots", slots)
    monkeypatch.setattr(runtime, "event_timeout", 0.3)
    async with client.as_user(owner).websocket() as ws:
        loop = asyncio.get_running_loop()
        started = loop.time()
        answer = await ws.subscribe("lobby")
        assert loop.time() - started < 2
        assert answer["type"] == "error" and answer["error"]["code"] == "busy", answer
        assert (await ws.ping("p"))["type"] == "pong"  # the connection is kept
        assert not runtime.hub.subscribers("lobby")


async def test_a_credential_re_check_runs_while_subscription_re_checks_hold_every_turn(
    shop: ShopFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        membership = await _membership(owner)
        key = await client.api_keys.create(org=membership.organization_id)
        runtime = _runtime(client)
        held = asyncio.Semaphore(1)
        await held.acquire()  # subscription re-checks hold every re-check turn (a stalled database)
        monkeypatch.setattr(runtime, "recheck_slots", held)
        async with client.as_api_key(key).websocket() as ws:
            (await client.as_user(owner).call("revoke_api_key", {"id": key.model.id})).ok()
            assert await ws.closed(timeout=3) == CloseCode.REVOKED  # noticed at once, not after them


async def test_subscription_re_checks_take_a_process_wide_turn(
    shop: ShopFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        runtime = _runtime(client)
        async with client.as_user(owner).websocket() as ws:
            for channel in ("alerts", "lobby"):
                assert (await ws.subscribe(channel))["type"] == "subscribed"
            (connection,) = runtime.hub.connections()
            monkeypatch.setattr(runtime, "recheck_slots", asyncio.Semaphore(1))
            original = runtime.check_subscribe
            running, most = 0, 0

            async def counts(*args: Any) -> None:
                nonlocal running, most
                running += 1
                most = max(most, running)
                await asyncio.sleep(0.05)
                running -= 1
                await original(*args)

            monkeypatch.setattr(runtime, "check_subscribe", counts)
            await asyncio.gather(*(connection._recheck_subscriptions() for _ in range(3)))  # pyright: ignore[reportPrivateUsage]
            assert most == 1


async def test_a_subscription_re_check_past_the_bound_drops_the_subscription(
    shop: ShopFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        runtime = _runtime(client)
        async with client.as_user(owner).websocket() as ws:
            assert (await ws.subscribe("lobby"))["type"] == "subscribed"
            (connection,) = runtime.hub.connections()
            slots = asyncio.Semaphore(1)
            await slots.acquire()  # no turn comes
            monkeypatch.setattr(runtime, "recheck_slots", slots)
            monkeypatch.setattr(runtime, "event_timeout", 0.3)
            await asyncio.wait_for(connection._recheck_subscriptions(), 2)  # pyright: ignore[reportPrivateUsage]
            assert await ws.receive_json(timeout=3) == {"type": "unsubscribed", "id": None, "channel": "lobby"}
            assert (await ws.ping("p"))["type"] == "pong"


async def test_waiting_for_a_credential_turn_counts_against_the_bound(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await client.users.create(org="Acme")
    runtime = _runtime(client)
    slots = asyncio.Semaphore(1)
    await slots.acquire()
    monkeypatch.setattr(runtime, "credential_slots", slots)
    monkeypatch.setattr(runtime, "event_timeout", 0.3)
    async with client.as_user(owner).websocket() as ws:
        (connection,) = runtime.hub.connections()
        await asyncio.wait_for(connection.recheck(), 2)  # gives up within the bound: no turn ever came
        assert (await ws.ping("p"))["type"] == "pong"  # a re-check that cannot run keeps the connection
