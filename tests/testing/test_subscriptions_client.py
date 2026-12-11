"""The test client's GraphQL subscription helpers: `client.subscribe`, `client.graphql_socket`,
`GraphQLSubscription` and `graphql_docs.subscription_document`."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from bast import Settings
from bast.realtime import CloseCode
from bast.testing import TestClient
from bast.testing.graphql_docs import subscription_document
from bast.testing.websocket import GraphQLSocket, WebSocketClosed
from tests.subscriptions.support import call, place, team
from tests.testing.conftest import built_app

ORDERS = "subscription { orderCreated { id item } }"


# --- subscribing -----------------------------------------------------------------------------------


async def test_subscribe_collects_events_as_the_caller(subscribing: TestClient) -> None:
    _, buyer, _ = await team(subscribing)
    async with subscribing.as_user(buyer).subscribe(ORDERS) as orders:
        first = await place(subscribing, buyer, "tea")
        second = await place(subscribing, buyer, "cake")
        assert await orders.next() == {"data": {"orderCreated": {"id": first, "item": "tea"}}}
        assert (await orders.next())["data"]["orderCreated"]["id"] == second
        assert [event["data"]["orderCreated"]["item"] for event in orders.events] == ["tea", "cake"]
        await orders.no_event()
        assert orders.error is None and not orders.completed


async def test_subscribe_passes_variables_and_the_operation_name(subscribing: TestClient) -> None:
    _, buyer, _ = await team(subscribing)
    mine, other = await place(subscribing, buyer, "tea"), await place(subscribing, buyer, "cake")
    document = "subscription Watch($id: Int) { orderUpdated(id: $id) { id item } } subscription Other { orderCreated { id } }"
    async with subscribing.as_user(buyer).subscribe(document, {"id": mine}, operation_name="Watch") as watched:
        await call(subscribing, buyer, "rename_order", order_id=other, item="pie")
        await call(subscribing, buyer, "rename_order", order_id=mine, item="coffee")
        assert (await watched.next())["data"] == {"orderUpdated": {"id": mine, "item": "coffee"}}


async def test_two_subscriptions_on_one_socket_each_get_their_own_events(subscribing: TestClient) -> None:
    owner, buyer, _ = await team(subscribing)
    async with subscribing.as_user(owner).graphql_socket() as socket:
        orders = await socket.subscribe(ORDERS)
        alerts = await socket.subscribe("subscription { alertsRaised }")
        await call(subscribing, owner, "raise_alert", text="fire")
        order = await place(subscribing, buyer)
        # The order's frame arrives after the alert's, yet waiting for it first loses neither.
        assert (await orders.next())["data"]["orderCreated"]["id"] == order
        assert (await alerts.next())["data"] == {"alertsRaised": {"text": "fire"}}
        await alerts.no_event()
        assert len(orders.events) == len(alerts.events) == 1


async def test_a_document_the_schema_refuses_is_the_subscriptions_error(subscribing: TestClient) -> None:
    _, buyer, _ = await team(subscribing)
    async with subscribing.as_user(buyer).subscribe("subscription { nothingHere }") as refused:
        with pytest.raises(AssertionError) as raised:
            await refused.next()
        assert "nothingHere" in str(raised.value.args[0])
        assert refused.error is not None and "nothingHere" in refused.error[0]["message"]
        with pytest.raises(AssertionError):  # and it stays refused
            await refused.next()


async def test_a_refused_subscribe_check_is_a_next_with_errors_then_completed(subscribing: TestClient) -> None:
    _, buyer, _ = await team(subscribing)
    async with subscribing.as_user(buyer).subscribe("subscription { alertsRaised }") as alerts:  # needs the owner role
        payload = await alerts.next()
        assert payload["data"] is None and payload["errors"]
        with pytest.raises(AssertionError, match="completed"):
            await alerts.next()
        assert alerts.completed


async def test_next_times_out_without_an_event(subscribing: TestClient) -> None:
    _, buyer, _ = await team(subscribing)
    async with subscribing.as_user(buyer).subscribe(ORDERS) as orders:
        with pytest.raises(TimeoutError):
            await orders.next(timeout=0.05)


async def test_no_event_fails_when_one_arrives(subscribing: TestClient) -> None:
    _, buyer, _ = await team(subscribing)
    async with subscribing.as_user(buyer).subscribe(ORDERS) as orders:
        await place(subscribing, buyer)
        with pytest.raises(AssertionError, match="Expected no event"):
            await orders.no_event(wait=2.0)


async def test_complete_ends_the_subscription_from_this_side(subscribing: TestClient) -> None:
    _, buyer, _ = await team(subscribing)
    async with subscribing.as_user(buyer).graphql_socket() as socket:
        orders = await socket.subscribe(ORDERS)
        await orders.complete()
        assert orders.completed
        await place(subscribing, buyer)
        with pytest.raises(AssertionError, match="completed"):
            await orders.next()


# --- the socket ------------------------------------------------------------------------------------


async def test_graphql_socket_without_authenticating_leaves_init_to_the_test(subscribing: TestClient) -> None:
    owner, _, _ = await team(subscribing)
    view = subscribing.as_user(owner)
    async with view.graphql_socket(authenticate=False) as socket:
        assert socket.subprotocol == "graphql-transport-ws" and socket.ack is None
        ack = await socket.init(await view._credential())  # pyright: ignore[reportPrivateUsage]
        assert isinstance(ack, dict) and ack["type"] == "connection_ack" and socket.ack == ack
    async with view.graphql_socket(authenticate=False) as socket:
        refused = await socket.init({"token": "not-a-token"})
        assert isinstance(refused, int) and refused != 1000
        assert socket.close_code == refused


async def test_a_second_connection_init_closes_the_socket(subscribing: TestClient) -> None:
    owner, _, _ = await team(subscribing)
    async with subscribing.as_user(owner).graphql_socket() as socket:
        assert await socket.init({}) == CloseCode.TOO_MANY_CONNECTIONS == 4429
        with pytest.raises(WebSocketClosed):
            await socket.receive_json()


async def test_an_anonymous_socket_is_acked(subscribing: TestClient) -> None:
    async with subscribing.anonymous().graphql_socket() as socket:
        assert socket.ack is not None


async def test_the_server_ping_is_answered_with_pong() -> None:
    inbox: asyncio.Queue[Any] = asyncio.Queue()
    outbox: asyncio.Queue[Any] = asyncio.Queue()
    task = asyncio.create_task(asyncio.sleep(10))
    try:
        socket = GraphQLSocket(inbox, outbox, task)
        await outbox.put({"type": "websocket.send", "text": '{"type": "ping"}'})
        await socket._pump(1.0)  # pyright: ignore[reportPrivateUsage]
        assert inbox.get_nowait() == {"type": "websocket.receive", "text": '{"type":"pong"}'}
    finally:
        task.cancel()


async def test_a_frame_for_no_subscription_is_reported() -> None:
    inbox: asyncio.Queue[Any] = asyncio.Queue()
    outbox: asyncio.Queue[Any] = asyncio.Queue()
    task = asyncio.create_task(asyncio.sleep(10))
    try:
        socket = GraphQLSocket(inbox, outbox, task)
        await outbox.put({"type": "websocket.send", "text": '{"type": "next", "id": "x", "payload": {}}'})
        with pytest.raises(AssertionError, match="no subscription"):
            await socket._pump(1.0)  # pyright: ignore[reportPrivateUsage]
    finally:
        task.cancel()


# --- what is served --------------------------------------------------------------------------------


async def test_subscribe_without_a_subscription_type_is_a_lookup_error(client: TestClient) -> None:
    with pytest.raises(LookupError, match="subscriptions are not served"):
        async with client.subscribe("subscription { x }"):
            pass
    with pytest.raises(LookupError, match="subscriptions are not served"):
        async with client.graphql_socket():
            pass


async def test_subscribe_without_realtime_is_a_lookup_error(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    features = ("database", "auth", "organizations", "audit")
    configured = settings.model_copy(update={"rate_limit_store": "memory"})
    async with built_app("tests.apps.subscriptionshop", features, tmp_path, configured) as app, TestClient(app) as client:
        with pytest.raises(LookupError, match="subscriptions are not served"):
            async with client.subscribe(ORDERS):
                pass


# --- subscription_document -------------------------------------------------------------------------


async def test_subscription_document_selects_the_scalars_by_default(subscribing: TestClient) -> None:
    schema = subscribing.app.graphql_schema
    document, variables = subscription_document(schema, "orderCreated")
    assert document == "subscription { orderCreated { id item ownerId customerId organizationId createdAt updatedAt } }"
    assert variables == {}


async def test_subscription_document_declares_arguments_as_variables(subscribing: TestClient) -> None:
    schema = subscribing.app.graphql_schema
    document, variables = subscription_document(schema, "orderUpdated", arguments={"id": 3}, select="id item")
    assert document == "subscription($id: Int) { orderUpdated(id: $id) { id item } }"
    assert variables == {"id": 3}
    document, variables = subscription_document(schema, "orderDeleted", arguments={"id": 3})
    assert document == "subscription($id: Int!) { orderDeleted(id: $id) }" and variables == {"id": 3}  # an id: no selection


async def test_subscription_document_for_a_json_event_has_no_selection(subscribing: TestClient) -> None:
    document, _ = subscription_document(subscribing.app.graphql_schema, "alertsRaised")
    assert document == "subscription { alertsRaised }"


async def test_subscription_document_refuses_what_the_schema_lacks(subscribing: TestClient) -> None:
    schema = subscribing.app.graphql_schema
    with pytest.raises(LookupError, match="nothingHere"):
        subscription_document(schema, "nothingHere")
    with pytest.raises(ValueError, match="no argument"):
        subscription_document(schema, "orderCreated", arguments={"id": 1})


async def test_a_generated_document_runs(subscribing: TestClient) -> None:
    _, buyer, _ = await team(subscribing)
    order = await place(subscribing, buyer, "tea")
    document, variables = subscription_document(subscribing.app.graphql_schema, "orderUpdated", arguments={"id": order})
    async with subscribing.as_user(buyer).subscribe(document, variables) as updated:
        await call(subscribing, buyer, "rename_order", order_id=order, item="coffee")
        assert (await updated.next())["data"]["orderUpdated"]["item"] == "coffee"


async def test_sockets_opened_one_after_another_each_wait_for_their_own_subscription(subscribing: TestClient) -> None:
    owner, buyer, other = await team(subscribing)
    async with subscribing.as_user(buyer).graphql_socket() as first, subscribing.as_user(other).graphql_socket() as second:
        assert first.subscriptions == {} and second.subscriptions == {}
        mine = await first.subscribe(ORDERS)
        order = await place(subscribing, buyer)  # caused at once: the check had passed
        theirs = await second.subscribe(ORDERS)
        own = await place(subscribing, other)
        assert (await mine.next())["data"]["orderCreated"]["id"] == order
        assert (await theirs.next())["data"]["orderCreated"]["id"] == own
        assert mine.id.split("-")[0] != theirs.id.split("-")[0]


async def test_the_package_exports_the_subscription_helpers() -> None:
    import bast.testing

    assert bast.testing.GraphQLSocket is GraphQLSocket
    assert bast.testing.GraphQLSubscription.__name__ == "GraphQLSubscription"
