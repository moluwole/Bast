"""Push: subscribing checks a policy, publications leave only once the transaction commits, reach only
connections in the same organization, and each pushed record passes the receiver's `get` policy and list
scopes, re-read as them."""

from typing import Any

import pytest

from bast import realtime
from bast._context import context, system
from bast.errors import ConfigurationError, MissingContextError
from bast.testing import TestClient
from tests.realtime.conftest import ShopFactory


async def _member(client: TestClient, owner: Any, role: str = "member") -> Any:
    from bast.organizations.models import Membership, Organization

    async with context(actor=system("t"), org=None, label="t"):
        membership = (await Membership.where(user_id=owner.id).get())[0]
        org = await Organization.find(membership.organization_id)
    return await client.users.create(org=org, role=role)


def _code(answer: dict[str, Any]) -> str:
    assert answer["type"] == "error", answer
    return answer["error"]["code"]


async def test_a_topic_checks_its_policy(client: TestClient) -> None:
    owner = await client.users.create(org="Acme")
    member = await _member(client, owner)
    async with client.as_user(owner).websocket() as ws:
        assert await ws.subscribe("alerts") == {"type": "subscribed", "id": "s1", "channel": "alerts"}
    async with client.as_user(member).websocket() as ws:
        assert _code(await ws.subscribe("alerts")) == "forbidden"
        assert _code(await ws.subscribe("no-such-channel")) == "not_found"
        assert _code(await ws.subscribe("widgets.1")) == "not_found"


async def test_a_publication_reaches_subscribers_after_the_commit(client: TestClient) -> None:
    owner = await client.users.create(org="Acme")
    async with client.as_user(owner).websocket() as ws:
        await ws.subscribe("alerts")
        assert (await ws.call("announce", {"text": "hello"}))["type"] == "result"
        assert await ws.next_message() == {"type": "message", "channel": "alerts", "event": "published", "data": {"text": "hello"}}


async def test_a_rolled_back_action_publishes_nothing(client: TestClient) -> None:
    owner = await client.users.create(org="Acme")
    async with client.as_user(owner).websocket() as ws:
        await ws.subscribe("alerts")
        assert _code(await ws.call("announce", {"text": "x", "fail": True})) == "internal_error"
        await ws.no_message()


async def test_another_organizations_publication_never_arrives(client: TestClient) -> None:
    first = await client.users.create(org="First")
    second = await client.users.create(org="Second")
    async with client.as_user(first).websocket() as one, client.as_user(second).websocket() as two:
        await one.subscribe("alerts")
        await two.subscribe("alerts")
        await one.call("announce", {"text": "for first"})
        assert (await one.next_message())["data"] == {"text": "for first"}
        await two.no_message()


async def test_publications_over_rest_reach_websocket_subscribers(client: TestClient) -> None:
    owner = await client.users.create(org="Acme")
    async with client.as_user(owner).websocket() as ws:
        await ws.subscribe("alerts")
        (await client.as_user(owner).call("announce", {"text": "via rest"})).ok()
        assert (await ws.next_message())["data"] == {"text": "via rest"}


async def test_unsubscribing_stops_delivery(client: TestClient) -> None:
    owner = await client.users.create(org="Acme")
    async with client.as_user(owner).websocket() as ws:
        await ws.subscribe("alerts")
        assert await ws.unsubscribe("alerts") == {"type": "unsubscribed", "id": "u2", "channel": "alerts"}
        await ws.call("announce", {"text": "x"})
        await ws.no_message()


async def test_subscriptions_per_connection_are_limited(shop: ShopFactory) -> None:
    async with shop(realtime_max_subscriptions=1) as client:
        owner = await client.users.create(org="Acme")
        async with client.as_user(owner).websocket() as ws:
            await ws.subscribe("alerts")
            assert (await ws.subscribe("alerts"))["type"] == "subscribed"  # again: already counted
            assert _code(await ws.subscribe("lobby")) == "bad_request"


async def test_anonymous_connections_get_public_topics_of_no_organization(client: TestClient) -> None:
    async with client.anonymous().websocket() as ws:
        await ws.subscribe("lobby")
        await client.anonymous().call("shout", {"text": "hi"})
        assert (await ws.next_message())["data"] == {"text": "hi"}


async def _order(client: TestClient, owner: Any, item: str = "tea") -> int:
    async with client.as_user(owner).websocket() as ws:
        return (await ws.call("place_order", {"item": item}))["data"]["id"]


async def test_a_record_channel_checks_get_and_the_list_scope(client: TestClient) -> None:
    owner = await client.users.create(org="Acme")
    buyer = await _member(client, owner)
    other = await _member(client, owner)
    stranger = await client.users.create(org="Elsewhere")
    order = await _order(client, buyer)
    async with client.as_user(buyer).websocket() as ws:
        assert (await ws.subscribe(f"orders.{order}"))["type"] == "subscribed"
    async with client.as_user(owner).websocket() as ws:
        assert (await ws.subscribe(f"orders.{order}"))["type"] == "subscribed"
    async with client.as_user(other).websocket() as ws:
        assert _code(await ws.subscribe(f"orders.{order}")) == "not_found"  # the scope hides it
    async with client.as_user(stranger).websocket() as ws:
        assert _code(await ws.subscribe(f"orders.{order}")) == "not_found"  # another organization's
        assert _code(await ws.subscribe("orders.999999")) == "not_found"


async def test_a_pushed_record_is_re_read_as_each_receiver(client: TestClient) -> None:
    owner = await client.users.create(org="Acme")
    buyer = await _member(client, owner)
    order = await _order(client, buyer)
    async with client.as_user(owner).websocket() as boss, client.as_user(buyer).websocket() as was:
        await boss.subscribe(f"orders.{order}")
        await was.subscribe(f"orders.{order}")
        answer = await boss.call("reassign", {"order_id": order, "owner_id": owner.id})
        assert answer["type"] == "result"
        pushed = await boss.next_message()
        assert pushed["channel"] == f"orders.{order}" and pushed["event"] == "updated"
        assert pushed["data"]["owner_id"] == owner.id and pushed["data"]["id"] == order
        await was.no_message()  # no longer the buyer's: the scope hides it now


async def test_a_record_the_receiver_may_not_get_is_skipped(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = await client.users.create(org="Acme")
    buyer = await _member(client, owner)
    order = await _order(client, buyer)
    async with client.as_user(buyer).websocket() as ws:
        await ws.subscribe(f"orders.{order}")
        from bast import policies

        original = policies._policies["orders.get"]  # pyright: ignore[reportPrivateUsage]
        monkeypatch.setitem(policies._policies, "orders.get", lambda actor, record: False)  # pyright: ignore[reportPrivateUsage]
        await client.as_user(buyer).call("touch", {"order_id": order})
        await ws.no_message()
        monkeypatch.setitem(policies._policies, "orders.get", original)  # pyright: ignore[reportPrivateUsage]
        await client.as_user(buyer).call("touch", {"order_id": order})
        assert (await ws.next_message())["event"] == "touched"


async def test_a_deleted_record_sends_its_id(client: TestClient) -> None:
    owner = await client.users.create(org="Acme")
    order = await _order(client, owner)
    async with client.as_user(owner).websocket() as ws:
        await ws.subscribe(f"orders.{order}")
        await ws.call("cancel", {"order_id": order})
        assert await ws.next_message() == {"type": "message", "channel": f"orders.{order}", "event": "deleted", "data": {"id": order}}


async def test_publishing_needs_a_context(client: TestClient) -> None:
    with pytest.raises(MissingContextError):
        realtime.publish("alerts", {"x": 1})


async def test_topic_data_must_be_json(client: TestClient) -> None:
    async with context(actor=system("t"), org=None, label="t"):
        with pytest.raises(ConfigurationError, match="JSON"):
            realtime.publish("alerts", {"x": object()})


async def test_publishing_to_an_undeclared_topic_is_refused(client: TestClient) -> None:
    async with context(actor=system("t"), org=None, label="t"):
        with pytest.raises(ConfigurationError, match="not declared"):
            realtime.publish("nope", {})


def test_channel_names_are_checked() -> None:
    with pytest.raises(ConfigurationError, match="record channel"):
        realtime.channel("orders.1", policy="public")
    with pytest.raises(ConfigurationError, match="channel name"):
        realtime.channel("Bad Name!", policy="public")
    realtime.channel("same", policy="public")
    realtime.channel("same", policy="public")  # again, the same: harmless (a module imported twice)
    with pytest.raises(ConfigurationError, match="already declared"):
        realtime.channel("same", policy="other")


async def test_system_code_publishes_to_an_organization(client: TestClient) -> None:
    owner = await client.users.create(org="Acme")
    async with client.as_user(owner).websocket() as ws:
        await ws.subscribe("alerts")
        organization = ws.ready["organization"]
        async with context(actor=system("cron"), org=None, label="t"):
            realtime.publish("alerts", {"from": "cron"}, organization_id=organization, event="nightly")
        assert await ws.next_message() == {"type": "message", "channel": "alerts", "event": "nightly", "data": {"from": "cron"}}


async def test_a_client_too_slow_for_its_publications_is_closed_1013(shop: ShopFactory) -> None:
    import asyncio

    from bast.realtime import CloseCode

    async with shop(realtime_send_queue=2) as client:
        owner = await client.users.create(org="Acme")
        async with client.as_user(owner).websocket() as ws:
            await ws.subscribe("alerts")
            runtime = client.app._hooks.realtime  # pyright: ignore[reportPrivateUsage]
            assert runtime is not None
            (connection,) = runtime.hub.connections()
            stall = asyncio.Event()

            async def stalled(text: str) -> None:
                await stall.wait()

            connection._ws.send_text = stalled  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]
            for number in range(5):
                (await client.as_user(owner).call("announce", {"text": str(number)})).ok()
            assert await ws.closed() == CloseCode.SLOW_CLIENT


async def test_without_the_feature_publishing_sends_nowhere(shop: ShopFactory) -> None:
    async with shop(features=("database", "auth", "organizations", "audit")) as client:
        owner = await client.users.create(org="Acme")
        (await client.as_user(owner).call("announce", {"text": "x"})).ok()


async def test_a_topic_whose_policy_is_not_registered_fails_the_build(
    shop: ShopFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast.realtime import channels

    monkeypatch.setitem(channels._topics, "ghost", "ghost.read")  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(ConfigurationError, match="ghost.read"):
        async with shop():
            pass


async def test_a_record_channel_has_one_name(client: TestClient) -> None:
    owner = await client.users.create(org="Acme")
    order = await _order(client, owner)
    async with client.as_user(owner).websocket() as ws:
        assert _code(await ws.subscribe(f"orders.0{order}")) == "not_found"


async def test_a_push_never_reaches_a_connection_that_unsubscribed_meanwhile(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    owner = await client.users.create(org="Acme")
    order = await _order(client, owner)
    runtime = client.app._hooks.realtime  # pyright: ignore[reportPrivateUsage]
    assert runtime is not None
    reading, release = asyncio.Event(), asyncio.Event()
    original = runtime._read_as  # pyright: ignore[reportPrivateUsage]

    async def slow(*args: Any) -> Any:
        reading.set()
        await release.wait()
        return await original(*args)

    monkeypatch.setattr(runtime, "_read_as", slow)
    async with client.as_user(owner).websocket() as ws:
        await ws.subscribe(f"orders.{order}")
        await client.as_user(owner).call("touch", {"order_id": order})
        await asyncio.wait_for(reading.wait(), 3)
        await ws.unsubscribe(f"orders.{order}")
        release.set()
        await ws.no_message(wait=0.3)


async def test_topic_data_is_taken_when_published(client: TestClient) -> None:
    owner = await client.users.create(org="Acme")
    async with client.as_user(owner).websocket() as ws:
        await ws.subscribe("alerts")
        organization = ws.ready["organization"]
        data = {"n": 1}
        async with context(actor=system("t"), org=None, label="t"):
            realtime.publish("alerts", data, organization_id=organization)
            data["n"] = 2
        assert (await ws.next_message())["data"] == {"n": 1}


async def test_deliver_filters_by_exact_organization(client: TestClient) -> None:
    first = await client.users.create(org="First")
    async with client.as_user(first).websocket() as ws:
        await ws.subscribe("alerts")
        runtime = client.app._hooks.realtime  # pyright: ignore[reportPrivateUsage]
        assert runtime is not None
        mine = ws.ready["organization"]
        for organization in (None, mine + 1000):
            await runtime.deliver({"kind": "topic", "organization": organization, "channel": "alerts", "event": "x", "data": 1})
        await ws.no_message()
        await runtime.deliver({"kind": "topic", "organization": mine, "channel": "alerts", "event": "x", "data": 1})
        assert (await ws.next_message())["data"] == 1


async def test_publications_past_the_inbox_are_dropped_and_logged(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import asyncio

    from bast.realtime import runtime as runtime_module

    runtime = client.app._hooks.realtime  # pyright: ignore[reportPrivateUsage]
    assert runtime is not None
    monkeypatch.setattr(runtime, "_inbox", asyncio.Queue(maxsize=1))
    monkeypatch.setattr(runtime_module, "_INBOX_SIZE", 1)
    monkeypatch.setattr(runtime.hub, "has_subscribers", lambda channel: True)  # as if someone here listened
    message = {"kind": "topic", "organization": None, "channel": "lobby", "event": "e", "data": 1}
    for _ in range(3):  # the worker has not run yet: the first waits, the rest overflow
        await runtime.receive(message)
    assert "publications behind" in caplog.text


async def test_publications_arrive_in_order(client: TestClient) -> None:
    owner = await client.users.create(org="Acme")
    order = await _order(client, owner)
    async with client.as_user(owner).websocket() as ws:
        await ws.subscribe(f"orders.{order}")
        await ws.subscribe("alerts")
        await ws.call("touch", {"order_id": order})
        await ws.call("announce", {"text": "after"})
        events = [(await ws.next_message())["event"] for _ in range(2)]
        assert events == ["touched", "published"]


def test_a_record_channel_name_has_no_trailing_newline() -> None:
    from bast.realtime.channels import RECORD_CHANNEL

    assert RECORD_CHANNEL.match("orders.42") and not RECORD_CHANNEL.match("orders.42\n")


async def test_a_subscribe_checked_as_a_caller_since_replaced_is_checked_again(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import dataclasses

    owner = await client.users.create(org="Acme")
    runtime = client.app._hooks.realtime  # pyright: ignore[reportPrivateUsage]
    assert runtime is not None
    original = runtime.check_subscribe
    seen: list[Any] = []
    checking, release = asyncio.Event(), asyncio.Event()

    async def held(channel: str, actor: Any, organization_id: Any) -> None:
        seen.append(actor)
        if len(seen) == 1:
            checking.set()
            await release.wait()
        await original(channel, actor, organization_id)

    monkeypatch.setattr(runtime, "check_subscribe", held)
    async with client.as_user(owner).websocket() as ws:
        (connection,) = runtime.hub.connections()
        answer = asyncio.ensure_future(ws.subscribe("alerts"))
        await asyncio.wait_for(checking.wait(), 3)
        demoted = dataclasses.replace(connection.caller.actor, roles=frozenset())
        connection.caller = dataclasses.replace(connection.caller, actor=demoted)  # a re-check ran meanwhile
        release.set()
        assert _code(await answer) == "forbidden"
        assert seen[-1] is demoted


async def test_subscribing_is_rate_limited_per_connection(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.realtime import connection as connection_module

    monkeypatch.setattr(connection_module, "_SUBSCRIBE_BURST", 2)
    monkeypatch.setattr(connection_module, "_SUBSCRIBES_PER_SECOND", 0.01)
    owner = await client.users.create(org="Acme")
    async with client.as_user(owner).websocket() as ws:
        assert (await ws.subscribe("alerts"))["type"] == "subscribed"
        await ws.unsubscribe("alerts")
        assert (await ws.subscribe("alerts"))["type"] == "subscribed"
        await ws.unsubscribe("alerts")
        assert _code(await ws.subscribe("alerts")) == "rate_limited"
