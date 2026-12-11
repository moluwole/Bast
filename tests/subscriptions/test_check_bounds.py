"""Process-wide bounds on the GraphQL door's checks (17tnw2bt1ww): subscribe checks take a turn of
`Realtime.subscribe_slots` across every connection; a credential re-resolve still runs while subscription
re-checks hold every `recheck_slots` turn on a stalled database; and the bound covers the wait for a turn."""

import asyncio
from contextlib import AsyncExitStack
from typing import Any

import pytest

from bast._context import context, system
from bast.realtime import CloseCode
from tests.subscriptions.conftest import AppFactory
from tests.subscriptions.support import acked, graphql, runtime, team, until

ORDERS = "subscription { orderCreated { id } }"


async def _membership(user: Any) -> Any:
    from bast.organizations.models import Membership

    async with context(actor=system("t"), org=None, label="t"):
        return (await Membership.where(user_id=user.id).get())[0]


async def _demote(user: Any) -> None:
    membership = await _membership(user)
    async with context(actor=system("t"), org=None, label="t"):
        membership.role = "member"
        await membership.save()


async def test_subscribe_checks_never_exceed_the_bound_across_connections(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast import _graphql_subscriptions as module

    async with shop(realtime_recheck_interval=3600) as client:
        owner, _, _ = await team(client)
        monkeypatch.setattr(runtime(), "subscribe_slots", asyncio.Semaphore(2))
        original = module.check_subscribe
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

        monkeypatch.setattr(module, "check_subscribe", stalled)
        async with AsyncExitStack() as stack:
            sockets = [await stack.enter_async_context(graphql(client, owner)) for _ in range(4)]
            ids = [await socket.subscribe(ORDERS) for socket in sockets]
            await until(lambda: running == 2)
            await asyncio.sleep(0.2)
            assert most == 2  # four connections subscribing at once: two checks run, the others wait their turn
            release.set()
            for socket, id in zip(sockets, ids, strict=True):
                await until(lambda socket=socket, id=id: socket.connection.streams[id].ready.is_set())
        assert most == 2


async def test_waiting_for_a_subscribe_turn_counts_against_the_bound(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner, _, _ = await team(client)
        slots = asyncio.Semaphore(1)
        await slots.acquire()  # every turn held by checks that never end
        monkeypatch.setattr(runtime(), "subscribe_slots", slots)
        monkeypatch.setattr(runtime(), "event_timeout", 0.3)
        async with graphql(client, owner) as socket:
            loop = asyncio.get_running_loop()
            started = loop.time()
            id = await socket.subscribe(ORDERS)
            frame = await socket.frame()
            assert loop.time() - started < 2
            assert frame["type"] == "next" and frame["id"] == id, frame
            assert [error["extensions"]["code"] for error in frame["payload"]["errors"]] == ["busy"]
            assert (await socket.frame())["type"] == "complete"
            await until(lambda: not socket.connection.streams)


async def test_a_credential_re_check_runs_while_subscription_re_checks_hold_every_turn(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast import _graphql_subscriptions as module

    async with shop(realtime_recheck_interval=3600) as client:
        owner, _, _ = await team(client)
        other, _, _ = await team(client, "Globex")
        membership = await _membership(other)
        key = await client.api_keys.create(org=membership.organization_id)
        credential = await client.as_api_key(key)._credential()  # pyright: ignore[reportPrivateUsage]
        monkeypatch.setattr(runtime(), "recheck_slots", asyncio.Semaphore(2))
        async with graphql(client, owner) as busy, acked(client, credential) as revoked:
            for _ in range(3):
                await busy.subscribed(ORDERS)
            stuck = asyncio.Event()
            entered = 0

            async def stalls(*args: Any) -> None:  # the database stalls under the subscription re-checks
                nonlocal entered
                entered += 1
                await stuck.wait()

            monkeypatch.setattr(module, "check_subscribe", stalls)
            await _demote(owner)
            rechecking = asyncio.create_task(busy.connection.recheck())
            await until(lambda: entered == 2)  # subscription re-checks now hold every re-check turn
            loop = asyncio.get_running_loop()
            started = loop.time()
            (await client.as_user(other).call("revoke_api_key", {"id": key.model.id})).ok()
            assert await revoked.ws.closed(timeout=3) == CloseCode.REVOKED
            assert loop.time() - started < 2  # noticed at once, not after the stalled re-checks
            stuck.set()
            await asyncio.wait_for(rechecking, 5)


async def test_waiting_for_a_subscription_re_check_turn_counts_against_the_bound(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner, _, _ = await team(client)
        async with graphql(client, owner) as socket:
            id = await socket.subscribed(ORDERS)
            slots = asyncio.Semaphore(1)
            await slots.acquire()  # no turn comes
            monkeypatch.setattr(runtime(), "recheck_slots", slots)
            monkeypatch.setattr(runtime(), "event_timeout", 0.3)
            await _demote(owner)
            await asyncio.wait_for(socket.connection.recheck(), 2)
            frame = await socket.frame()
            assert frame["type"] == "error" and frame["id"] == id, frame
            assert [error["extensions"]["code"] for error in frame["payload"]] == ["busy"]
            assert not socket.connection.streams
