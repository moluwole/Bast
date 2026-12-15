"""A subscription holds a query's guarantees for as long as it runs: refused as the same query would be, ended
with its connection when the credential expires (4440), is revoked (4441) or its member is removed (4442), and
checked again when the caller's roles change (refused: an `error` frame, the rest of the connection kept);
shutting down closes 1001."""

from collections.abc import AsyncIterator
from typing import Any

import pytest

from bast._context import context, system
from bast.realtime import CloseCode
from bast.testing import TestClient
from tests.subscriptions.conftest import AppFactory
from tests.subscriptions.support import Socket, acked, call, graphql, place, runtime, team, until


@pytest.fixture
async def client(shop: AppFactory) -> AsyncIterator[TestClient]:
    async with shop() as running:
        yield running


async def _membership(user: Any) -> Any:
    from bast.organizations.models import Membership

    async with context(actor=system("t"), org=None, label="t"):
        return (await Membership.where(user_id=user.id).get())[0]


async def _ended(socket: Socket, code: int) -> None:
    """The socket closes with `code`, and its subscriptions ended with it: no stream left, no key held."""
    assert await socket.ws.closed(timeout=15) == code
    await until(lambda: not socket.connection.streams)
    assert not socket.connection.ids_by_key
    assert socket.connection not in runtime().hub.subscribers("gql/model/orders/created")


# --- policy parity ----------------------------------------------------------------------------------


async def test_a_subscription_refused_by_policy_matches_the_query_refusal(client: TestClient) -> None:
    query = await client.graphql("query { orders { items { id } } }")  # anonymous: `orders.list` refuses
    assert query["data"] is None or query["data"]["orders"] is None
    async with acked(client, {}) as socket:
        id = await socket.subscribe("subscription { orderCreated { id } }")
        refused = await socket.frame()
        assert refused["type"] == "next" and refused["id"] == id
        assert refused["payload"]["data"] is None
        error, expected = refused["payload"]["errors"][0], query["errors"][0]
        assert (error["message"], error["extensions"]["code"]) == (expected["message"], expected["extensions"]["code"])
        assert await socket.frame() == {"id": id, "type": "complete"}


async def test_a_subscription_to_a_record_not_seen_matches_the_query_refusal(client: TestClient) -> None:
    owner, buyer, other = await team(client)
    order = await place(client, buyer)
    query = await client.as_user(other).graphql("query($id: Int!) { order(id: $id) { id } }", {"id": order})
    async with graphql(client, other) as socket:
        id = await socket.subscribe("subscription($id: Int) { orderUpdated(id: $id) { id } }", id=order)
        refused = await socket.frame()
        assert refused["type"] == "next" and refused["payload"]["data"] is None
        error, expected = refused["payload"]["errors"][0], query["errors"][0]
        assert (error["message"], error["extensions"]["code"]) == (expected["message"], expected["extensions"]["code"])
        assert error["extensions"]["code"] == "not_found"
        assert await socket.frame() == {"id": id, "type": "complete"}


# --- the connection's credential ----------------------------------------------------------------------


async def test_an_expired_token_closes_4440_mid_subscription(client: TestClient) -> None:
    from bast.auth.tokens import issue_access_token

    owner, _, _ = await team(client)
    membership = await _membership(owner)
    token = issue_access_token(owner.id, ttl=6)  # room for a slow handshake on a loaded machine
    async with acked(client, {"token": token, "organization": membership.organization_id}) as socket:
        id = await socket.subscribed("subscription { orderCreated { id } }")
        order = await place(client, owner)
        assert await socket.data(id) == {"orderCreated": {"id": order}}
        await _ended(socket, CloseCode.EXPIRED)


async def test_a_revoked_api_key_closes_4441_mid_subscription(shop: AppFactory) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner, _, _ = await team(client)
        membership = await _membership(owner)
        key = await client.api_keys.create(org=membership.organization_id)
        credential = await client.as_api_key(key)._credential()  # pyright: ignore[reportPrivateUsage]
        async with acked(client, credential) as socket:
            id = await socket.subscribed("subscription { orderCreated { id } }")
            order = await place(client, owner)
            assert await socket.data(id) == {"orderCreated": {"id": order}}
            (await client.as_user(owner).call("revoke_api_key", {"id": key.model.id})).ok()
            await _ended(socket, CloseCode.REVOKED)


async def test_a_removed_member_closes_4442_mid_subscription(shop: AppFactory) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner, buyer, _ = await team(client)
        async with graphql(client, buyer) as socket:
            id = await socket.subscribed("subscription { orderCreated { id } }")
            order = await place(client, buyer)
            assert await socket.data(id) == {"orderCreated": {"id": order}}
            org = socket.connection.caller.organization_id
            (await client.as_user(owner).in_org(org).call("remove_member", {"user_id": buyer.id})).ok()
            await _ended(socket, CloseCode.REMOVED)


async def test_a_suspended_member_closes_4442_mid_subscription(shop: AppFactory) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner, buyer, _ = await team(client)
        async with graphql(client, buyer) as socket:
            id = await socket.subscribed("subscription { orderCreated { id } }")
            order = await place(client, buyer)
            assert await socket.data(id) == {"orderCreated": {"id": order}}
            org = socket.connection.caller.organization_id
            (await client.as_user(owner).in_org(org).call("suspend_member", {"user_id": buyer.id})).ok()
            await _ended(socket, CloseCode.REMOVED)


async def test_shutdown_closes_1001(client: TestClient) -> None:
    owner, _, _ = await team(client)
    async with graphql(client, owner) as socket:
        await socket.subscribed("subscription { orderCreated { id } }")
        await runtime().shut_down()
        await _ended(socket, CloseCode.GOING_AWAY)


# --- role changes ----------------------------------------------------------------------------------


async def _demote(user: Any) -> None:
    membership = await _membership(user)
    async with context(actor=system("t"), org=None, label="t"):
        membership.role = "member"
        await membership.save()


async def test_a_role_drop_ends_the_subscription_with_forbidden_and_keeps_the_connection(shop: AppFactory) -> None:
    async with shop(realtime_recheck_interval=0.2) as client:
        owner, buyer, _ = await team(client)
        async with graphql(client, owner) as socket:
            alerts = await socket.subscribed("subscription { alertsRaised }")  # `alerts.read`: the owner role
            orders = await socket.subscribed("subscription { orderCreated { id } }")
            await _demote(owner)
            ended = await socket.frame()
            assert ended["type"] == "error" and ended["id"] == alerts, ended
            assert [error["extensions"]["code"] for error in ended["payload"]] == ["forbidden"]
            connection = socket.connection
            assert set(connection.streams) == {orders}  # the id is free again
            assert not runtime().hub.has_subscribers("gql/event/alerts.raised")  # its key released
            # The other subscription runs on, as the caller now is: a member sees only their own orders.
            await place(client, buyer)
            own = await place(client, owner)
            assert await socket.data(orders) == {"orderCreated": {"id": own}}
            # The id can be used again: refused now, as any new subscription would be.
            payload = {"query": "subscription { alertsRaised }"}
            await socket.ws.send_json({"id": alerts, "type": "subscribe", "payload": payload})
            refused = await socket.frame()
            assert refused["type"] == "next" and refused["payload"]["errors"][0]["extensions"]["code"] == "forbidden"
            assert await socket.frame() == {"id": alerts, "type": "complete"}


async def test_a_role_drop_hides_a_watched_record_with_not_found(shop: AppFactory) -> None:
    async with shop(realtime_recheck_interval=0.2) as client:
        owner, buyer, _ = await team(client)
        order = await place(client, buyer)
        async with graphql(client, owner) as socket:
            id = await socket.subscribed("subscription($id: Int) { orderUpdated(id: $id) { id } }", id=order)
            await _demote(owner)  # no longer sees the buyer's orders
            ended = await socket.frame()
            assert ended["type"] == "error" and ended["id"] == id, ended
            assert [error["extensions"]["code"] for error in ended["payload"]] == ["not_found"]
            assert not socket.connection.streams


async def test_a_role_change_gives_each_subscription_the_new_caller(shop: AppFactory) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner, _, _ = await team(client)
        async with graphql(client, owner) as socket:
            id = await socket.subscribed("subscription { orderCreated { id } }")
            connection = socket.connection
            await _demote(owner)
            await connection.recheck()
            assert "owner" not in connection.caller.actor.roles
            context = connection._contexts[id]  # pyright: ignore[reportPrivateUsage]
            assert (context.caller.actor, context.caller.organization_id) == (
                connection.caller.actor, connection.caller.organization_id,
            )


async def test_a_subscription_checked_during_a_role_change_is_checked_as_the_new_caller(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from bast import _graphql_subscriptions as module

    async with shop(realtime_recheck_interval=3600) as client:
        owner, _, _ = await team(client)
        async with graphql(client, owner) as socket:
            original = module.check_subscribe
            started, release = asyncio.Event(), asyncio.Event()
            callers: list[Any] = []

            async def held(field: Any, arguments: Any, caller: Any) -> None:
                callers.append(caller)
                if len(callers) == 1:  # the subscribe's own check, as the owner: held until roles changed
                    started.set()
                    await release.wait()
                await original(field, arguments, caller)

            monkeypatch.setattr(module, "check_subscribe", held)
            id = await socket.subscribe("subscription { alertsRaised }")
            await asyncio.wait_for(started.wait(), 3)
            await _demote(owner)
            await socket.connection.recheck()
            release.set()
            refused = await socket.frame()  # checked again as the member the owner now is
            assert refused["type"] == "next" and refused["id"] == id
            assert refused["payload"]["errors"][0]["extensions"]["code"] == "forbidden"
            assert await socket.frame() == {"id": id, "type": "complete"}
            assert len(callers) == 2 and "owner" not in callers[1].actor.roles


async def test_a_re_check_that_cannot_run_ends_the_subscription(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast import policies

    async with shop(realtime_recheck_interval=3600) as client:
        owner, _, _ = await team(client)
        async with graphql(client, owner) as socket:
            id = await socket.subscribed("subscription { orderCreated { id } }")

            async def down(*args: Any) -> None:
                raise RuntimeError("database down")

            original = policies.check
            monkeypatch.setattr(policies, "check", down)  # the check answers internal_error: it could not run
            await _demote(owner)
            await socket.connection.recheck()
            monkeypatch.setattr(policies, "check", original)
            ended = await socket.frame()
            assert ended["type"] == "error" and ended["id"] == id, ended
            assert [error["extensions"]["code"] for error in ended["payload"]] == ["internal_error"]
            assert not socket.connection.streams  # fails closed: the client subscribes again, and is checked
            assert not runtime().hub.has_subscribers("gql/model/orders/created")
            again = await socket.subscribed("subscription { orderCreated { id } }")
            order = await place(client, owner)
            assert await socket.data(again) == {"orderCreated": {"id": order}}


async def test_a_demoted_member_whose_re_check_failed_gets_no_owner_only_event(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast import policies

    async with shop(realtime_recheck_interval=3600) as client:
        owner, buyer, _ = await team(client)
        async with graphql(client, owner) as socket:
            id = await socket.subscribed("subscription { alertsRaised }")  # `alerts.read`: the owner role
            original = policies.check
            failures = [RuntimeError("database down")]

            async def once(*args: Any, **kwargs: Any) -> None:
                if failures:
                    raise failures.pop()
                await original(*args, **kwargs)

            monkeypatch.setattr(policies, "check", once)
            await _demote(owner)
            await socket.connection.recheck()  # roles changed; the subscription's check fails once
            await socket.connection.recheck()
            monkeypatch.setattr(policies, "check", original)
            assert "owner" not in socket.connection.caller.actor.roles
            (await client.as_user(owner).call("raise_alert", {"text": "owner-only secret"})).ok()
            ended = await socket.frame()
            assert ended["type"] == "error" and ended["id"] == id, ended
            assert [error["extensions"]["code"] for error in ended["payload"]] == ["internal_error"]
            await socket.ws.send_json({"type": "ping"})
            assert await socket.frame() == {"type": "pong"}  # and no `next` carrying the alert, before or after


async def test_a_re_check_after_the_connection_stopped_does_nothing(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast import _graphql_subscriptions as module

    async with shop(realtime_recheck_interval=3600) as client:
        owner, _, _ = await team(client)
        async with graphql(client, owner) as socket:
            await socket.subscribed("subscription { orderCreated { id } }")
            connection = socket.connection
            checked: list[Any] = []

            async def record(*args: Any) -> None:
                checked.append(args)

            monkeypatch.setattr(module, "check_subscribe", record)
            connection.close_soon(CloseCode.GOING_AWAY, "bye")
            await until(lambda: connection._stopped and not connection.streams)  # pyright: ignore[reportPrivateUsage]
            await connection._recheck_subscriptions()  # pyright: ignore[reportPrivateUsage]
            assert checked == []
            assert not connection._contexts  # pyright: ignore[reportPrivateUsage]



async def test_a_watched_record_the_get_policy_refuses_is_forbidden(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast import policies

    owner, buyer, _ = await team(client)
    order = await place(client, buyer, "hidden")
    original = policies._policies["orders.get"]  # pyright: ignore[reportPrivateUsage]

    def unless_hidden(actor: Any, record: Any) -> bool:
        return record is not None and record.item != "hidden" and original(actor, record)

    # In the buyer's list scope (their own order), but the `get` policy refuses it.
    monkeypatch.setitem(policies._policies, "orders.get", unless_hidden)  # pyright: ignore[reportPrivateUsage]
    query = await client.as_user(buyer).graphql("query($id: Int!) { order(id: $id) { id } }", {"id": order})
    assert query["errors"][0]["extensions"]["code"] == "forbidden"
    async with graphql(client, buyer) as socket:
        for document in (
            "subscription($id: Int) { orderUpdated(id: $id) { id } }",
            "subscription($id: Int!) { orderDeleted(id: $id) }",
        ):
            id = await socket.subscribe(document, id=order)
            refused = await socket.frame()
            assert refused["type"] == "next" and refused["id"] == id and refused["payload"]["data"] is None
            assert [error["extensions"]["code"] for error in refused["payload"]["errors"]] == ["forbidden"]
            assert await socket.frame() == {"id": id, "type": "complete"}
        assert not socket.connection.streams


async def test_a_row_read_for_the_old_caller_is_not_delivered_after_a_re_check(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    async with shop(realtime_recheck_interval=3600) as client:
        owner, buyer, _ = await team(client)
        async with graphql(client, owner) as socket:
            id = await socket.subscribed("subscription { orderCreated { id } }")
            realtime = runtime()
            original = realtime._read_record  # pyright: ignore[reportPrivateUsage]
            started, release = asyncio.Event(), asyncio.Event()

            async def held(*args: Any, **kwargs: Any) -> Any:
                record = await original(*args, **kwargs)  # read as the owner, who sees every order
                started.set()
                await release.wait()
                return record

            monkeypatch.setattr(realtime, "_read_record", held)
            await place(client, buyer)
            await asyncio.wait_for(started.wait(), 3)
            await _demote(owner)
            await socket.connection.recheck()  # a member now: the buyer's order is no longer theirs to see
            monkeypatch.setattr(realtime, "_read_record", original)
            release.set()
            own = await place(client, owner)
            # The row read as the owner never reaches the member: their first event is their own order.
            assert await socket.data(id) == {"orderCreated": {"id": own}}


async def test_a_re_check_that_never_returns_ends_each_subscription_busy_within_the_bound(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from bast import _graphql_subscriptions as module

    async with shop(realtime_recheck_interval=3600) as client:
        owner, _, _ = await team(client)
        async with graphql(client, owner) as socket:
            first = await socket.subscribed("subscription { orderCreated { id } }")
            second = await socket.subscribed("subscription { alertsRaised }")
            stuck = asyncio.Event()

            async def stalls(*args: Any, **kwargs: Any) -> None:
                await stuck.wait()  # a subscribe check whose database never answers

            await _demote(owner)
            monkeypatch.setattr(runtime(), "event_timeout", 0.3)
            monkeypatch.setattr(module, "check_subscribe", stalls)
            loop = asyncio.get_running_loop()
            started = loop.time()
            await asyncio.wait_for(socket.connection.recheck(), 3)
            frames = {frame["id"]: frame for frame in [await socket.frame(), await socket.frame()]}
            assert loop.time() - started < 0.9  # both within about the bound, not one bound after the other
            stuck.set()
            assert set(frames) == {first, second}
            for frame in frames.values():
                assert frame["type"] == "error", frame
                assert [error["extensions"]["code"] for error in frame["payload"]] == ["busy"]
            assert not socket.connection.streams  # fails closed, as other re-check failures do
            assert not socket.connection.ids_by_key


async def test_subscription_re_checks_share_the_process_wide_re_check_slots(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from bast import _graphql_subscriptions as module

    async with shop(realtime_recheck_interval=3600) as client:
        owner, _, _ = await team(client)
        async with graphql(client, owner) as socket:
            for document in (
                "subscription { orderCreated { id } }",
                "subscription { alertsRaised }",
                "subscription { orderUpdated { id } }",
            ):
                await socket.subscribed(document)
            running = 0
            most = 0

            async def counts(*args: Any, **kwargs: Any) -> None:
                nonlocal running, most
                running += 1
                most = max(most, running)
                await asyncio.sleep(0.05)
                running -= 1

            await _demote(owner)
            monkeypatch.setattr(runtime(), "recheck_slots", asyncio.Semaphore(1))
            monkeypatch.setattr(module, "check_subscribe", counts)
            await asyncio.wait_for(socket.connection.recheck(), 5)
            assert most == 1  # no more subscription checks at once than the process allows
            assert len(socket.connection.streams) == 3  # every check passed: all kept


async def test_json_data_checked_for_the_old_caller_is_not_delivered_after_a_re_check(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from bast import policies

    async with shop(realtime_recheck_interval=3600) as client:
        monkeypatch.setitem(policies._policies, "alerts.read", lambda actor, record: True)  # pyright: ignore[reportPrivateUsage]
        owner, _, _ = await team(client)
        async with graphql(client, owner) as socket:
            id = await socket.subscribed("subscription { alertsRaised }")
            realtime = runtime()
            original = realtime._allowed  # pyright: ignore[reportPrivateUsage]
            started, release = asyncio.Event(), asyncio.Event()

            async def held(*args: Any, **kwargs: Any) -> Any:
                allowed = await original(*args, **kwargs)  # checked for the owner
                started.set()
                await release.wait()
                return allowed

            monkeypatch.setattr(realtime, "_allowed", held)
            await call(client, owner, "raise_alert", text="checked for the owner")
            await asyncio.wait_for(started.wait(), 3)
            await _demote(owner)
            await socket.connection.recheck()  # a member now: the subscription is kept, as its new caller
            monkeypatch.setattr(realtime, "_allowed", original)
            release.set()
            await call(client, owner, "raise_alert", text="checked for the member")
            # The value checked for the owner never reaches the member: their first event is the second one.
            assert await socket.data(id) == {"alertsRaised": {"text": "checked for the member"}}
