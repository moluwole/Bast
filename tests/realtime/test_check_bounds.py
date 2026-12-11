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
from tests.subscriptions.support import until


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
        await until(lambda: running == 2)
        await asyncio.sleep(0.2)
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


async def test_a_check_past_the_bound_gives_its_turn_back(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await client.users.create(org="Acme")
    runtime = _runtime(client)
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr(runtime, "subscribe_slots", slots)
    monkeypatch.setattr(runtime, "event_timeout", 0.3)
    hanging, _ = await _hang_checks(runtime, monkeypatch)  # the check holds the turn, then never answers
    async with client.as_user(owner).websocket() as ws:
        answer = await ws.subscribe("lobby")
        assert hanging.is_set() and answer["error"]["code"] == "busy", answer
        assert not slots.locked()  # the timed-out check gave its turn back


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
            recheck = connection._recheck_subscriptions  # pyright: ignore[reportPrivateUsage]
            await asyncio.gather(*(recheck() for _ in range(3)))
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


async def _hang_checks(runtime: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Make every subscribe check hang until the second event is set; the first is set once one is hanging."""
    original = runtime.check_subscribe
    hanging, release = asyncio.Event(), asyncio.Event()

    async def hangs(*args: Any) -> None:
        hanging.set()
        await release.wait()
        await original(*args)

    monkeypatch.setattr(runtime, "check_subscribe", hangs)
    return hanging, release


async def test_a_demoted_member_receives_no_push_while_their_re_check_is_pending(
    shop: ShopFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.realtime.test_push import _member  # pyright: ignore[reportPrivateUsage]

    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        announcer = await _member(client, owner)
        runtime = _runtime(client)
        async with client.as_user(owner).websocket() as ws:
            assert (await ws.subscribe("alerts"))["type"] == "subscribed"
            (connection,) = runtime.hub.connections()
            hanging, release = await _hang_checks(runtime, monkeypatch)
            membership = await _membership(owner)
            async with context(actor=system("t"), org=None, label="t"):
                membership.role = "member"  # may no longer read `alerts`
                await membership.save()
            rechecking = asyncio.create_task(connection.recheck())
            await asyncio.wait_for(hanging.wait(), 3)  # the role change is seen; the channel's check is stalled
            (await client.as_user(announcer).call("announce", {"text": "for owners only"})).ok()
            with pytest.raises(TimeoutError):
                await ws.receive_json(timeout=0.3)  # held while the check is pending
            release.set()
            await asyncio.wait_for(rechecking, 3)
            assert await ws.receive_json(timeout=3) == {"type": "unsubscribed", "id": None, "channel": "alerts"}


async def test_pushes_resume_once_a_pending_re_check_passes(
    shop: ShopFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        runtime = _runtime(client)
        async with client.as_user(owner).websocket() as ws:
            assert (await ws.subscribe("alerts"))["type"] == "subscribed"
            (connection,) = runtime.hub.connections()
            hanging, release = await _hang_checks(runtime, monkeypatch)
            rechecking = asyncio.create_task(connection._recheck_subscriptions())  # pyright: ignore[reportPrivateUsage]
            await asyncio.wait_for(hanging.wait(), 3)
            (await client.as_user(owner).call("announce", {"text": "during"})).ok()
            with pytest.raises(TimeoutError):
                await ws.receive_json(timeout=0.3)
            release.set()
            await asyncio.wait_for(rechecking, 3)
            (await client.as_user(owner).call("announce", {"text": "after"})).ok()
            pushed = await ws.receive_json(timeout=3)
            assert pushed["channel"] == "alerts" and pushed["data"] == {"text": "after"}, pushed


async def test_a_revocation_whose_re_check_timed_out_is_retried_until_it_runs(
    shop: ShopFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        membership = await _membership(owner)
        key = await client.api_keys.create(org=membership.organization_id)
        runtime = _runtime(client)
        slots = asyncio.Semaphore(4)
        for _ in range(4):
            await slots.acquire()  # every credential turn busy past the bound
        monkeypatch.setattr(runtime, "credential_slots", slots)
        monkeypatch.setattr(runtime, "event_timeout", 0.3)
        async with client.as_api_key(key).websocket() as ws:
            (await client.as_user(owner).call("revoke_api_key", {"id": key.model.id})).ok()
            await asyncio.sleep(0.6)  # the forced re-check has timed out at least once
            for _ in range(4):
                slots.release()
            assert await ws.closed(timeout=5) == CloseCode.REVOKED  # retried, not dropped until the next interval


async def test_a_re_check_a_refused_call_asks_for_does_not_wait_for_a_turn(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await client.users.create(org="Acme")
    runtime = _runtime(client)
    slots = asyncio.Semaphore(1)
    await slots.acquire()
    monkeypatch.setattr(runtime, "credential_slots", slots)
    async with client.as_user(owner).websocket():
        (connection,) = runtime.hub.connections()
        connection.recheck_soon()  # best effort: skipped while revocations hold every turn
        await asyncio.wait_for(connection._rechecking, 0.5)  # pyright: ignore[reportPrivateUsage]
        assert slots.locked()


async def test_a_timeout_inside_the_check_is_not_taken_for_the_bound(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await client.users.create(org="Acme")
    runtime = _runtime(client)

    async def driver_timeout(*args: Any) -> None:
        raise TimeoutError("the driver's own timeout")

    monkeypatch.setattr(runtime, "check_subscribe", driver_timeout)
    async with client.as_user(owner).websocket() as ws:
        answer = await ws.subscribe("lobby")
        assert answer["error"]["code"] == "internal_error", answer  # an error in the check, not a busy process


async def test_a_record_read_for_the_old_roles_is_not_sent_after_they_changed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dataclasses

    from tests.realtime.test_push import _order  # pyright: ignore[reportPrivateUsage]

    owner = await client.users.create(org="Acme")
    order = await _order(client, owner)
    runtime = _runtime(client)
    original = runtime._read_as  # pyright: ignore[reportPrivateUsage]
    reading, release = asyncio.Event(), asyncio.Event()

    async def read_as(*args: Any) -> Any:
        read = await original(*args)  # read as the owner, with the owner's roles
        reading.set()
        await release.wait()
        return read

    async with client.as_user(owner).websocket() as ws:
        assert (await ws.subscribe(f"orders.{order}"))["type"] == "subscribed"
        (connection,) = runtime.hub.connections()
        monkeypatch.setattr(runtime, "_read_as", read_as)
        await client.as_user(owner).call("touch", {"order_id": order})
        await asyncio.wait_for(reading.wait(), 3)
        actor = connection.caller.actor  # the roles change, and the channel's re-check passes, meanwhile
        connection.caller = dataclasses.replace(connection.caller, actor=dataclasses.replace(actor, roles=frozenset()))
        release.set()
        with pytest.raises(TimeoutError):
            await ws.receive_json(timeout=0.5)  # what the old roles could read is never sent
