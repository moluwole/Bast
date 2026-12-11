"""Delivering GraphQL subscription events: each record is re-read as the subscriber (organization, list scopes,
`get` policy) before their selection runs over it; nothing crosses organizations; `deleted` reaches only
subscribers of that id; events keep their order; and a subscription that falls behind closes the connection
1013."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest

from bast.graphql import PATH
from bast.hooks import get_hooks
from bast.realtime import CloseCode
from bast.realtime.graphql_ws import GRAPHQL_TRANSPORT_WS, GraphQLConnection
from bast.realtime.runtime import Realtime
from bast.testing import TestClient
from bast.testing.websocket import TestWebSocket, WebSocketClosed, connect
from tests.subscriptions.conftest import AppFactory
from tests.support.caller_counts import count_request_queries


@pytest.fixture
async def client(shop: AppFactory) -> AsyncIterator[TestClient]:
    async with shop() as running:
        yield running


def runtime() -> Realtime:
    found = get_hooks().realtime
    assert found is not None
    return found


async def until(predicate: Any, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        assert loop.time() < deadline, "timed out"
        await asyncio.sleep(0.005)


@dataclass
class Socket:
    """A graphql-transport-ws socket, acked, and the server's connection behind it."""

    ws: TestWebSocket
    connection: GraphQLConnection
    count: int = 0

    async def subscribe(self, query: str, **variables: Any) -> str:
        self.count += 1
        id = f"s{self.count}"
        await self.ws.send_json({"id": id, "type": "subscribe", "payload": {"query": query, "variables": variables}})
        return id

    async def subscribed(self, query: str, **variables: Any) -> str:
        """Subscribe, and wait until the subscription's check passed (its keys are held from then on)."""
        id = await self.subscribe(query, **variables)

        def ready() -> bool:
            stream = self.connection.streams.get(id)
            return stream is not None and stream.ready.is_set()

        await until(ready)
        return id

    async def frame(self, timeout: float = 3.0) -> dict[str, Any]:
        return await self.ws.receive_json(timeout=timeout)

    async def data(self, id: str) -> Any:
        """The data of the next event, which must be subscription `id`'s and carry no errors."""
        received = await self.frame()
        assert received["type"] == "next" and received["id"] == id, received
        assert "errors" not in received["payload"], received
        return received["payload"]["data"]

    async def no_event(self, wait: float = 0.3) -> None:
        with pytest.raises(TimeoutError):
            received = await self.ws.receive_json(timeout=wait)
            raise AssertionError(f"unexpected {received!r}")


@asynccontextmanager
async def graphql(client: TestClient, user: Any) -> AsyncIterator[Socket]:
    """A socket acked as `user` in their only organization."""
    credential = await client.as_user(user)._credential()  # pyright: ignore[reportPrivateUsage]
    before = set(runtime().live)
    async with connect(client.app, PATH, subprotocols=(GRAPHQL_TRANSPORT_WS,)) as ws:
        await ws.send_json({"type": "connection_init", "payload": credential})
        ack = await ws.receive_json()
        assert ack["type"] == "connection_ack", ack
        (connection,) = [c for c in runtime().live if c not in before]
        assert isinstance(connection, GraphQLConnection)
        yield Socket(ws, connection)


async def team(client: TestClient, name: str = "Acme") -> tuple[Any, Any, Any]:
    """An organization's owner and two members."""
    org = await client.orgs.create(name)
    owner = await client.users.create(org=org, role="owner")
    first = await client.users.create(org=org, role="member")
    second = await client.users.create(org=org, role="member")
    return owner, first, second


async def place(client: TestClient, user: Any, item: str = "tea", **extra: Any) -> int:
    return (await client.as_user(user).call("place_order", {"item": item, **extra})).ok()["id"]


async def call(client: TestClient, user: Any, action: str, **values: Any) -> Any:
    return (await client.as_user(user).call(action, values)).ok()


# --- model changes --------------------------------------------------------------------------------


async def test_order_created_reaches_a_subscriber_with_its_selection(client: TestClient) -> None:
    owner, buyer, _ = await team(client)
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription { orderCreated { id item ownerId } }")
        order = await place(client, buyer, "tea")
        assert await socket.data(id) == {"orderCreated": {"id": order, "item": "tea", "ownerId": buyer.id}}


async def test_a_record_the_subscriber_cannot_see_is_not_delivered(client: TestClient) -> None:
    owner, buyer, other = await team(client)
    async with graphql(client, owner) as boss, graphql(client, other) as member:
        seen = await boss.subscribed("subscription { orderCreated { id } }")
        await member.subscribed("subscription { orderCreated { id } }")
        order = await place(client, buyer)
        assert await boss.data(seen) == {"orderCreated": {"id": order}}  # the owner role sees every order
        await member.no_event()  # another member's order: the list scope hides it


async def test_a_record_the_get_policy_refuses_is_not_delivered(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast import policies

    owner, buyer, _ = await team(client)
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription { orderCreated { id } }")
        original = policies._policies["orders.get"]  # pyright: ignore[reportPrivateUsage]
        monkeypatch.setitem(policies._policies, "orders.get", lambda actor, record: False)  # pyright: ignore[reportPrivateUsage]
        await place(client, buyer)
        await socket.no_event()
        monkeypatch.setitem(policies._policies, "orders.get", original)  # pyright: ignore[reportPrivateUsage]
        order = await place(client, buyer)
        assert await socket.data(id) == {"orderCreated": {"id": order}}


async def test_an_update_moving_a_record_out_of_scope_is_not_delivered(client: TestClient) -> None:
    owner, buyer, _ = await team(client)
    order = await place(client, buyer)
    async with graphql(client, owner) as boss, graphql(client, buyer) as was:
        seen = await boss.subscribed("subscription { orderUpdated { id ownerId } }")
        await was.subscribed("subscription { orderUpdated { id ownerId } }")
        await call(client, owner, "reassign_order", order_id=order, owner_id=owner.id)
        assert await boss.data(seen) == {"orderUpdated": {"id": order, "ownerId": owner.id}}
        await was.no_event()  # no longer the buyer's: re-read as them, the scope hides it


async def test_org_a_never_receives_org_b_events(client: TestClient) -> None:
    owner_a, _, _ = await team(client, "A")
    owner_b, _, _ = await team(client, "B")
    async with graphql(client, owner_a) as a, graphql(client, owner_b) as b:
        await a.subscribed("subscription { orderCreated { id } }")
        in_b = await b.subscribed("subscription { orderCreated { id } }")
        await a.subscribed("subscription { alertsRaised }")
        order = await place(client, owner_b)
        assert await b.data(in_b) == {"orderCreated": {"id": order}}
        await call(client, owner_b, "raise_alert", text="for B")
        await a.no_event()  # neither B's order nor B's alert


async def test_delivery_matches_the_organization_exactly(client: TestClient) -> None:
    owner, _, _ = await team(client)
    async with graphql(client, owner) as socket:
        id = await socket.subscribed("subscription { alertsRaised }")
        organization = socket.connection.caller.organization_id
        assert organization is not None
        for other in (None, organization + 1000):
            await runtime().deliver({"kind": "graphql", "organization": other, "key": "event/alerts.raised", "data": 1})
        await socket.no_event()
        await runtime().deliver({"kind": "graphql", "organization": organization, "key": "event/alerts.raised", "data": 2})
        assert await socket.data(id) == {"alertsRaised": 2}


async def test_order_updated_with_id_only_gets_that_order(client: TestClient) -> None:
    owner, buyer, _ = await team(client)
    mine, other = await place(client, buyer, "tea"), await place(client, buyer, "cake")
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription($id: Int) { orderUpdated(id: $id) { id item } }", id=mine)
        await call(client, buyer, "rename_order", order_id=other, item="pie")
        await call(client, buyer, "rename_order", order_id=mine, item="coffee")
        assert await socket.data(id) == {"orderUpdated": {"id": mine, "item": "coffee"}}
        await socket.no_event()


async def test_order_deleted_needs_a_visible_record_and_delivers_the_id(client: TestClient) -> None:
    owner, buyer, other = await team(client)
    order = await place(client, buyer)
    deleted = "subscription($id: Int!) { orderDeleted(id: $id) }"
    async with graphql(client, other) as stranger:
        id = await stranger.subscribe(deleted, id=order)
        refused = await stranger.frame()
        assert refused["type"] == "next" and refused["payload"]["data"] is None
        assert refused["payload"]["errors"][0]["extensions"]["code"] == "not_found"
        assert await stranger.frame() == {"id": id, "type": "complete"}
    unwatched = await place(client, buyer)
    async with graphql(client, buyer) as socket, graphql(client, owner) as boss:
        id = await socket.subscribed(deleted, id=order)
        await boss.subscribed(deleted, id=unwatched)
        await call(client, owner, "cancel_order", order_id=order)
        assert await socket.data(id) == {"orderDeleted": order}
        await boss.no_event()  # deleted reaches only the subscribers of that id


async def test_a_deleted_change_is_never_re_read(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, buyer, _ = await team(client)
    order = await place(client, buyer)
    reads: list[int] = []
    original = runtime()._read_record  # pyright: ignore[reportPrivateUsage]

    async def counted(*args: Any, **kwargs: Any) -> Any:
        reads.append(args[3])
        return await original(*args, **kwargs)

    monkeypatch.setattr(runtime(), "_read_record", counted)
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription($id: Int!) { orderDeleted(id: $id) }", id=order)
        await call(client, owner, "cancel_order", order_id=order)
        assert await socket.data(id) == {"orderDeleted": order}
    assert reads == []


async def test_one_re_read_per_subscriber_group(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, buyer, _ = await team(client)
    reads: list[tuple[Any, int | None]] = []
    original = runtime()._read_record  # pyright: ignore[reportPrivateUsage]

    async def counted(*args: Any, **kwargs: Any) -> Any:
        reads.append((args[1], args[2]))
        return await original(*args, **kwargs)

    monkeypatch.setattr(runtime(), "_read_record", counted)
    async with graphql(client, buyer) as one, graphql(client, buyer) as two, graphql(client, owner) as boss:
        first = await one.subscribed("subscription { orderCreated { id } }")
        second = await one.subscribed("subscription { orderCreated { item } }")
        third = await two.subscribed("subscription { orderCreated { id } }")
        fourth = await boss.subscribed("subscription { orderCreated { id } }")
        order = await place(client, buyer, "tea")
        got = [await one.frame(), await one.frame()]
        assert sorted((frame["id"], frame["payload"]["data"]["orderCreated"]) for frame in got) == [
            (first, {"id": order}), (second, {"item": "tea"}),
        ]
        assert await two.data(third) == {"orderCreated": {"id": order}}
        assert await boss.data(fourth) == {"orderCreated": {"id": order}}
    assert len(reads) == 2  # the buyer's group (two connections, three subscriptions) and the owner's
    assert {actor.id for actor, _ in reads} == {str(buyer.id), str(owner.id)}


# --- relations --------------------------------------------------------------------------------------


async def test_relation_fields_in_a_payload_load_in_one_batch(client: TestClient) -> None:
    owner, buyer, _ = await team(client)
    query = "subscription { orderCreated { id customer { name } lines { sku } } }"
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed(query)
        with count_request_queries(client.app.database.engine) as counts:
            order = await place(client, buyer, "tea", customer="Bo", skus=["A", "B", "C"])
            data = await socket.data(id)
    assert data == {"orderCreated": {"id": order, "customer": {"name": "Bo"}, "lines": [{"sku": s} for s in "ABC"]}}
    relations = {label: n for label, n in counts.by_label.items() if label.startswith("relation ")}
    assert relations == {"relation customer": 1, "relation lines": 1}


async def test_relation_load_limit_is_per_event(shop: AppFactory) -> None:
    async with shop(graphql_max_relation_loads=1) as client:
        owner, buyer, _ = await team(client)
        async with graphql(client, buyer) as socket:
            id = await socket.subscribed("subscription { orderCreated { lines { sku } } }")
            for sku in ("A", "B", "C"):
                await place(client, buyer, skus=[sku])
                assert await socket.data(id) == {"orderCreated": {"lines": [{"sku": sku}]}}
            two = await socket.subscribed("subscription { orderCreated { customer { name } lines { sku } } }")
            await place(client, buyer, skus=["D"])
            frames = {frame["id"]: frame for frame in [await socket.frame(), await socket.frame()]}
            assert frames[id]["payload"] == {"data": {"orderCreated": {"lines": [{"sku": "D"}]}}}
            errors = frames[two]["payload"]["errors"]
            assert [error["extensions"]["code"] for error in errors] == ["bad_request"]


# --- declared events ----------------------------------------------------------------------------------


async def test_a_declared_model_event_is_delivered(client: TestClient) -> None:
    owner, buyer, other = await team(client)
    order = await place(client, buyer, "tea")
    async with graphql(client, buyer) as socket, graphql(client, other) as stranger:
        id = await socket.subscribed("subscription { orderApproved { id item customer { name } } }")
        await stranger.subscribed("subscription { orderApproved { id } }")
        await call(client, buyer, "approve_order", order_id=order)
        assert await socket.data(id) == {"orderApproved": {"id": order, "item": "tea", "customer": {"name": "Ada"}}}
        await stranger.no_event()  # re-read as them: not theirs


async def test_a_json_event_checks_its_policy_on_subscribe(client: TestClient) -> None:
    owner, member, _ = await team(client)
    async with graphql(client, member) as refused:
        id = await refused.subscribe("subscription { alertsRaised }")
        answer = await refused.frame()
        assert answer["type"] == "next" and answer["payload"]["errors"][0]["extensions"]["code"] == "forbidden"
        assert await refused.frame() == {"id": id, "type": "complete"}
    async with graphql(client, owner) as socket:
        id = await socket.subscribed("subscription { alertsRaised }")
        await call(client, member, "raise_alert", text="fire")
        assert await socket.data(id) == {"alertsRaised": {"text": "fire"}}


async def test_a_queued_handler_event_still_delivers(client: TestClient) -> None:
    from bast.events import queued_handlers

    assert queued_handlers("order.approved")
    owner, buyer, _ = await team(client)
    order = await place(client, buyer)
    async with graphql(client, owner) as socket:
        id = await socket.subscribed("subscription { orderApproved { id } }")
        await call(client, buyer, "approve_order", order_id=order)
        assert await socket.data(id) == {"orderApproved": {"id": order}}


# --- order and slow subscribers ---------------------------------------------------------------------


async def test_events_keep_their_order(client: TestClient) -> None:
    owner, buyer, _ = await team(client)
    order = await place(client, buyer)
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription($id: Int) { orderUpdated(id: $id) { item } }", id=order)
        names = [f"item {n}" for n in range(8)]
        for name in names:
            await call(client, buyer, "rename_order", order_id=order, item=name)
        assert [(await socket.data(id))["orderUpdated"]["item"] for _ in names] == names


async def test_a_subscription_holds_its_keys_in_the_step_it_becomes_ready(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast._graphql_subscriptions import SubscriptionStream

    held_when_ready: list[bool] = []
    original = SubscriptionStream.mark_ready

    def mark_ready(stream: SubscriptionStream) -> None:
        original(stream)
        held_when_ready.append(runtime().hub.has_subscribers("gql/event/alerts.raised"))

    monkeypatch.setattr(SubscriptionStream, "mark_ready", mark_ready)
    owner, _, _ = await team(client)
    async with graphql(client, owner) as socket:
        await socket.subscribed("subscription { alertsRaised }")
    assert held_when_ready == [True]  # a publication delivered in that loop turn is not missed


async def test_a_subscriber_that_does_not_read_is_closed_1013(shop: AppFactory) -> None:
    async with shop(realtime_send_queue=2) as client:
        owner, _, _ = await team(client)
        async with graphql(client, owner) as socket:
            await socket.subscribed("subscription { alertsRaised }")
            organization = socket.connection.caller.organization_id
            for number in range(3):  # no await suspends between them: the subscription never runs meanwhile
                await runtime().deliver(
                    {"kind": "graphql", "organization": organization, "key": "event/alerts.raised", "data": number}
                )
            assert socket.connection.closing
            with pytest.raises(WebSocketClosed) as closed:
                while True:
                    await socket.frame()
            assert closed.value.code == CloseCode.SLOW_CLIENT == 1013


async def test_receive_queues_a_graphql_message_only_with_a_subscriber(client: TestClient) -> None:
    owner, buyer, _ = await team(client)
    order = await place(client, buyer)
    realtime = runtime()
    message = {"kind": "graphql", "organization": None, "key": "orders/updated", "model": "orders", "id": order}
    await realtime.receive(message)
    assert realtime._inbox.empty()  # pyright: ignore[reportPrivateUsage]
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription($id: Int) { orderUpdated(id: $id) { id } }", id=order)
        organization = socket.connection.caller.organization_id
        await realtime.receive({**message, "organization": organization})  # held under the id-scoped key only
        assert await socket.data(id) == {"orderUpdated": {"id": order}}
