"""Delivering GraphQL subscription events: each record is re-read as the subscriber (organization, list scopes,
`get` policy) before their selection runs over it; nothing crosses organizations; `deleted` reaches only
subscribers of that id; events keep their order; and a subscription that falls behind closes the connection
1013."""

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

import pytest

from bast.realtime import CloseCode
from bast.testing import TestClient
from bast.testing.websocket import WebSocketClosed
from tests.subscriptions.conftest import AppFactory
from tests.subscriptions.support import call, graphql, place, runtime, team, until
from tests.support.caller_counts import count_request_queries


@pytest.fixture
async def client(shop: AppFactory) -> AsyncIterator[TestClient]:
    async with shop() as running:
        yield running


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
        watched = await member.subscribed("subscription { orderCreated { id } }")
        order = await place(client, buyer)
        assert await boss.data(seen) == {"orderCreated": {"id": order}}  # the owner role sees every order
        own = await place(client, other)
        # Events reach a subscription in publication order: had the buyer's order reached the member (the
        # list scope hides it), it would have come first.
        assert await member.data(watched) == {"orderCreated": {"id": own}}


async def test_a_record_the_get_policy_refuses_is_not_delivered(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast import policies

    owner, buyer, _ = await team(client)
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription { orderCreated { id } }")
        original = policies._policies["orders.get"]  # pyright: ignore[reportPrivateUsage]

        def unless_hidden(actor: Any, record: Any) -> bool:
            return record is not None and record.item != "hidden" and original(actor, record)

        monkeypatch.setitem(policies._policies, "orders.get", unless_hidden)  # pyright: ignore[reportPrivateUsage]
        await place(client, buyer, "hidden")
        order = await place(client, buyer, "shown")
        assert await socket.data(id) == {"orderCreated": {"id": order}}  # the first, refused, never came


async def test_an_update_moving_a_record_out_of_scope_is_not_delivered(client: TestClient) -> None:
    owner, buyer, _ = await team(client)
    order, kept = await place(client, buyer), await place(client, buyer)
    async with graphql(client, owner) as boss, graphql(client, buyer) as was:
        seen = await boss.subscribed("subscription { orderUpdated { id ownerId } }")
        theirs = await was.subscribed("subscription { orderUpdated { id ownerId } }")
        await call(client, owner, "reassign_order", order_id=order, owner_id=owner.id)
        assert await boss.data(seen) == {"orderUpdated": {"id": order, "ownerId": owner.id}}
        await call(client, buyer, "rename_order", order_id=kept, item="cake")
        # No longer the buyer's: re-read as them, the scope hides it, so the next event is the later one.
        assert await was.data(theirs) == {"orderUpdated": {"id": kept, "ownerId": buyer.id}}


async def test_org_a_never_receives_org_b_events(client: TestClient) -> None:
    owner_a, _, _ = await team(client, "A")
    owner_b, _, _ = await team(client, "B")
    async with graphql(client, owner_a) as a, graphql(client, owner_b) as b:
        orders = await a.subscribed("subscription { orderCreated { id } }")
        in_b = await b.subscribed("subscription { orderCreated { id } }")
        alerts = await a.subscribed("subscription { alertsRaised }")
        order = await place(client, owner_b)
        assert await b.data(in_b) == {"orderCreated": {"id": order}}
        await call(client, owner_b, "raise_alert", text="for B")
        own = await place(client, owner_a)
        await call(client, owner_a, "raise_alert", text="for A")
        # Neither B's order nor B's alert: published first, they would be among A's first two events.
        got = [await a.frame(), await a.frame()]
        assert sorted((frame["id"], frame["payload"]["data"]) for frame in got) == sorted([
            (orders, {"orderCreated": {"id": own}}), (alerts, {"alertsRaised": {"text": "for A"}}),
        ])


async def test_delivery_matches_the_organization_exactly(client: TestClient) -> None:
    owner, _, _ = await team(client)
    async with graphql(client, owner) as socket:
        id = await socket.subscribed("subscription { alertsRaised }")
        organization = socket.connection.caller.organization_id
        assert organization is not None
        for other in (None, organization + 1000):
            await runtime().deliver({"kind": "graphql", "organization": other, "key": "event/alerts.raised", "data": 1})
        await runtime().deliver({"kind": "graphql", "organization": organization, "key": "event/alerts.raised", "data": 2})
        assert await socket.data(id) == {"alertsRaised": 2}  # the first event: neither 1 reached it


async def test_order_updated_with_id_only_gets_that_order(client: TestClient) -> None:
    owner, buyer, _ = await team(client)
    mine, other = await place(client, buyer, "tea"), await place(client, buyer, "cake")
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription($id: Int) { orderUpdated(id: $id) { id item } }", id=mine)
        await call(client, buyer, "rename_order", order_id=other, item="pie")
        await call(client, buyer, "rename_order", order_id=mine, item="coffee")
        assert await socket.data(id) == {"orderUpdated": {"id": mine, "item": "coffee"}}  # not the other's "pie"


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
        theirs = await boss.subscribed(deleted, id=unwatched)
        await call(client, owner, "cancel_order", order_id=order)
        assert await socket.data(id) == {"orderDeleted": order}
        await call(client, owner, "cancel_order", order_id=unwatched)
        # Deleted reaches only the subscribers of that id: the first deletion would have come first.
        assert await boss.data(theirs) == {"orderDeleted": unwatched}


async def test_a_deleted_subscription_completes_once_delivered_and_frees_its_slot(shop: AppFactory) -> None:
    async with shop(graphql_max_subscriptions=1) as client:
        owner, buyer, _ = await team(client)
        order, other = await place(client, buyer), await place(client, buyer)
        async with graphql(client, buyer) as socket:
            id = await socket.subscribed("subscription($id: Int!) { orderDeleted(id: $id) }", id=order)
            await call(client, owner, "cancel_order", order_id=order)
            assert await socket.data(id) == {"orderDeleted": order}
            assert await socket.frame() == {"id": id, "type": "complete"}  # it can never fire again
            assert not socket.connection.streams and not socket.connection.ids_by_key
            again = await socket.subscribed("subscription($id: Int!) { orderDeleted(id: $id) }", id=other)
            await call(client, owner, "cancel_order", order_id=other)
            assert await socket.data(again) == {"orderDeleted": other}


async def test_deleting_a_watched_record_completes_its_updated_subscriptions_and_frees_their_slots(
    shop: AppFactory,
) -> None:
    async with shop(graphql_max_subscriptions=2) as client:
        owner, buyer, _ = await team(client)
        order, other = await place(client, buyer), await place(client, buyer)
        updated = "subscription($id: Int) { orderUpdated(id: $id) { id } }"
        async with graphql(client, buyer) as socket:
            watched = await socket.subscribed(updated, id=order)
            kept = await socket.subscribed(updated, id=other)
            await call(client, owner, "cancel_order", order_id=order)
            assert await socket.frame() == {"id": watched, "type": "complete"}  # it can never fire again
            assert set(socket.connection.streams) == {kept}  # the other record's subscription goes on
            assert not runtime().hub.has_subscribers(f"gql/model/orders/updated/{order}")
            again = await socket.subscribed(updated, id=other)  # the slot is free under the limit
            await call(client, buyer, "rename_order", order_id=other, item="cake")
            frames = {frame["id"]: frame for frame in [await socket.frame(), await socket.frame()]}
            assert set(frames) == {kept, again}
            assert all(frame["payload"] == {"data": {"orderUpdated": {"id": other}}} for frame in frames.values())


async def test_deleting_a_record_ends_updated_subscriptions_only_in_its_organization(client: TestClient) -> None:
    owner, buyer, _ = await team(client)
    order = await place(client, buyer)
    realtime = runtime()
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription($id: Int) { orderUpdated(id: $id) { id } }", id=order)
        organization = socket.connection.caller.organization_id
        message = {"kind": "graphql", "key": "model/orders/deleted", "model": "orders", "id": order}
        await realtime.deliver({**message, "organization": organization + 1})  # another organization's record
        assert set(socket.connection.streams) == {id}
        await realtime.deliver({**message, "organization": organization})
        assert await socket.frame() == {"id": id, "type": "complete"}


async def test_losing_sight_of_a_watched_record_ends_its_subscriptions_with_not_found(client: TestClient) -> None:
    owner, buyer, _ = await team(client)
    order = await place(client, buyer)
    async with graphql(client, buyer) as socket:
        deleted = await socket.subscribed("subscription($id: Int!) { orderDeleted(id: $id) }", id=order)
        updated = await socket.subscribed("subscription($id: Int) { orderUpdated(id: $id) { id } }", id=order)
        await call(client, owner, "reassign_order", order_id=order, owner_id=owner.id)  # out of the buyer's scope
        ended = {frame["id"]: frame for frame in [await socket.frame(), await socket.frame()]}
        assert set(ended) == {deleted, updated}
        for frame in ended.values():
            assert frame["type"] == "error", frame
            assert [error["extensions"]["code"] for error in frame["payload"]] == ["not_found"]
            assert frame["payload"][0]["message"] == "Order not found"  # what `order(id:)` answers
        assert not socket.connection.streams and not socket.connection.ids_by_key
        await call(client, owner, "cancel_order", order_id=order)
        await socket.ws.send_json({"type": "ping"})
        assert await socket.frame() == {"type": "pong"}  # and the deletion's id never came


async def test_a_deleted_subscription_only_watches_updates(client: TestClient) -> None:
    owner, buyer, _ = await team(client)
    order = await place(client, buyer)
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription($id: Int!) { orderDeleted(id: $id) }", id=order)
        await call(client, buyer, "rename_order", order_id=order, item="cake")  # still the buyer's: nothing sent
        await call(client, owner, "cancel_order", order_id=order)
        assert await socket.data(id) == {"orderDeleted": order}
        assert await socket.frame() == {"id": id, "type": "complete"}


async def test_an_update_read_after_the_record_was_deleted_does_not_end_the_subscription(client: TestClient) -> None:
    owner, buyer, _ = await team(client)
    order = await place(client, buyer)
    realtime = runtime()
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription($id: Int!) { orderDeleted(id: $id) }", id=order)
        organization = socket.connection.caller.organization_id
        held: list[dict[str, Any]] = []
        publish = realtime.broker.publish

        async def hold(message: dict[str, Any]) -> None:
            held.append(message)

        realtime.broker.publish = hold  # type: ignore[method-assign]
        try:
            await call(client, owner, "cancel_order", order_id=order)
        finally:
            realtime.broker.publish = publish  # type: ignore[method-assign]
        # An `updated` published before the delete, delivered after it: the re-read finds nothing, which is
        # not the subscriber losing sight of the record.
        update = {"kind": "graphql", "organization": organization, "key": "model/orders/updated", "model": "orders"}
        await realtime.deliver({**update, "id": order})
        for message in held:
            await realtime.deliver(message)
        assert await socket.data(id) == {"orderDeleted": order}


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


async def test_nested_relations_in_a_payload_load_one_batch_per_level(client: TestClient) -> None:
    owner, buyer, _ = await team(client)
    query = "subscription { orderCreated { id lines { sku order { item customer { name } } } } }"
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed(query)
        with count_request_queries(client.app.database.engine) as counts:
            order = await place(client, buyer, "tea", customer="Bo", skus=["A", "B", "C"])
            data = await socket.data(id)
    line = {"order": {"item": "tea", "customer": {"name": "Bo"}}}
    assert data == {"orderCreated": {"id": order, "lines": [{"sku": s, **line} for s in "ABC"]}}
    relations = {label: n for label, n in counts.by_label.items() if label.startswith("relation ")}
    assert relations == {"relation lines": 1, "relation order": 1, "relation customer": 1}


@pytest.fixture
def loads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, int]]:
    """Every `load_related` call while the test runs: (relation, actor id, records)."""
    from bast._context import current_context
    from bast.models import persistence

    calls: list[tuple[str, str, int]] = []
    original = persistence.load_related

    async def counted(records: Any, name: str) -> Any:
        calls.append((name, str(current_context().actor.id), len(records)))
        return await original(records, name)

    monkeypatch.setattr(persistence, "load_related", counted)
    return calls


async def _relation_loads_for(client: TestClient, user: Any, queries: list[str], calls: list[Any]) -> list[Any]:
    """The relation loads one `place_order` by `user` costs with `queries` subscribed (as `user`, on one socket)."""
    async with graphql(client, user) as socket:
        ids = [await socket.subscribed(query) for query in queries]
        calls.clear()
        await place(client, user, "tea", customer="Bo", skus=["A", "B"])
        frames = [await socket.frame() for _ in ids]
        assert sorted(frame["id"] for frame in frames) == sorted(ids)
        assert all(frame["type"] == "next" and "errors" not in frame["payload"] for frame in frames), frames
        return sorted(calls)


async def test_identical_subscriptions_share_their_relation_loads(
    client: TestClient, loads: list[tuple[str, str, int]]
) -> None:
    owner, buyer, _ = await team(client)
    query = "subscription { orderCreated { id customer { name } lines { sku order { item customer { name } } } } }"
    one = await _relation_loads_for(client, buyer, [query], loads)
    many = await _relation_loads_for(client, buyer, [query] * 6, loads)
    assert one == many  # one statement per relation and level, however many subscribe
    assert [name for name, _, _ in one] == ["customer", "customer", "lines", "order"]


async def test_different_selections_of_one_caller_share_their_relation_loads(
    client: TestClient, loads: list[tuple[str, str, int]]
) -> None:
    owner, buyer, _ = await team(client)
    queries = [
        "subscription { orderCreated { customer { name } } }",
        "subscription { orderCreated { id customer { id } lines { sku } } }",
        "subscription { orderCreated { item lines { id order { id } } } }",
        "subscription { orderCreated { lines { sku } } }",
    ]
    assert [name for name, _, _ in await _relation_loads_for(client, buyer, queries, loads)] == [
        "customer", "lines", "order",
    ]


async def test_receiver_groups_never_share_relation_loads(
    client: TestClient, loads: list[tuple[str, str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast.realtime.graphql_ws import GraphQLConnection

    owner, buyer, _ = await team(client)
    rows: list[Any] = []
    original = GraphQLConnection.deliver

    def deliver(self: GraphQLConnection, key: str, record_id: int | None, value: Any) -> None:
        rows.append(value)
        original(self, key, record_id, value)

    monkeypatch.setattr(GraphQLConnection, "deliver", deliver)
    query = "subscription { orderCreated { customer { name } } }"
    async with graphql(client, owner) as boss, graphql(client, buyer) as socket:
        seen = [await boss.subscribed(query), await boss.subscribed(query)]
        theirs = [await socket.subscribed(query), await socket.subscribed(query)]
        loads.clear()
        await place(client, buyer, customer="Bo")
        for id in seen:
            assert await boss.data(id) == {"orderCreated": {"customer": {"name": "Bo"}}}
        for id in theirs:
            assert await socket.data(id) == {"orderCreated": {"customer": {"name": "Bo"}}}
    # One load per receiver group, each as its own actor: never one group's result for the other.
    assert sorted(loads) == sorted([("customer", str(owner.id), 1), ("customer", str(buyer.id), 1)])
    by_caller = {row.caller: row.loads for row in rows}
    caches = list(by_caller.values())
    assert len(caches) == 2 and caches[0] is not caches[1]
    assert all(cache.caller == caller for caller, cache in by_caller.items())


async def test_an_event_that_runs_too_long_ends_its_subscription_busy(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from bast.models import persistence

    owner, buyer, _ = await team(client)
    original = persistence.load_related
    stuck = asyncio.Event()

    async def hangs(records: Any, name: str) -> Any:
        if name == "lines":
            await stuck.wait()  # a stalled database call
        return await original(records, name)

    monkeypatch.setattr(persistence, "load_related", hangs)
    monkeypatch.setattr(runtime(), "event_timeout", 0.3)
    async with graphql(client, buyer) as socket:
        slow = await socket.subscribed("subscription { orderCreated { lines { sku } } }")
        fast = await socket.subscribed("subscription { orderCreated { id } }")
        order = await place(client, buyer, skus=["A"])
        frames = {frame["id"]: frame for frame in [await socket.frame(), await socket.frame()]}
        assert frames[fast]["payload"] == {"data": {"orderCreated": {"id": order}}}
        ended = frames[slow]
        assert ended["type"] == "error", ended
        assert [error["extensions"]["code"] for error in ended["payload"]] == ["busy"]
        assert ended["payload"][0]["message"] == "An event took too long to run: subscribe again"
        assert set(socket.connection.streams) == {fast}  # ended; the connection and the other go on
        stuck.set()


async def test_a_timeout_that_is_not_the_event_deadline_is_an_internal_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import AsyncGenerator

    _, buyer, _ = await team(client)
    schema = runtime().graphql_schema
    assert schema is not None

    async def subscribe(*args: Any, **kwargs: Any) -> AsyncGenerator[Any]:
        async def results() -> AsyncGenerator[Any]:
            raise TimeoutError  # a driver's own timeout, surfacing as one while the event deadline is unexpired
            yield

        return results()

    monkeypatch.setattr(schema, "subscribe", subscribe)
    async with graphql(client, buyer) as socket:
        id = await socket.subscribe("subscription { orderCreated { id } }")
        ended = await socket.frame()
        assert ended["type"] == "error" and ended["id"] == id, ended
        assert [error["extensions"]["code"] for error in ended["payload"]] == ["internal_error"]
        assert ended["payload"][0]["message"] == "Internal server error"
        assert not socket.connection.streams


def _stream_fails_on(monkeypatch: pytest.MonkeyPatch, marker: object, error: Exception) -> None:
    """Make every subscription's stream raise `error` when it takes `marker` from its queue: a failure inside
    Bast's own source stream (`_deliver`), not in a field."""
    from bast import _graphql_subscriptions as subscriptions

    original = subscriptions._Pending.get  # pyright: ignore[reportPrivateUsage]

    async def fails_on_marker(self: Any) -> Any:
        value = await original(self)
        if value is marker:
            raise error
        return value

    monkeypatch.setattr(subscriptions._Pending, "get", fails_on_marker)  # pyright: ignore[reportPrivateUsage]


async def test_a_failure_in_the_source_stream_is_an_internal_error_logged_with_its_field(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    _, buyer, _ = await team(client)
    secret = "postgres://admin:hunter2@db.internal/shop"
    boom = object()
    _stream_fails_on(monkeypatch, boom, RuntimeError(f"connection to {secret} lost"))
    caplog.set_level(logging.ERROR, logger="bast.graphql")
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription { orderCreated { id } }")
        other = await socket.subscribed("subscription { orderCreated { item } }")
        socket.connection.streams[id].put(boom)
        failed = await socket.frame()
        # Exactly this, so nothing of the exception (message, type, traceback) is in the frame.
        internal = {"message": "Internal server error", "extensions": {"code": "internal_error"}}
        assert failed == {"id": id, "type": "next", "payload": {"data": None, "errors": [internal]}}, failed
        assert await socket.frame() == {"id": id, "type": "complete"}
        assert set(socket.connection.streams) == {other}
        await place(client, buyer, "tea")
        assert await socket.data(other) == {"orderCreated": {"item": "tea"}}  # the others go on
    logged = [record for record in caplog.records if record.name == "bast.graphql" and record.exc_info]
    assert [record.getMessage() for record in logged] == ["Unhandled error in subscription orderCreated"]
    exc_info = logged[0].exc_info
    assert exc_info is not None and secret in str(exc_info[1])  # the detail stays server-side


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        pytest.param(
            "not_found", {"message": "Order not found", "extensions": {"code": "not_found"}}, id="client BastError"
        ),
        pytest.param(
            "graphql", {"message": "Refused here", "extensions": {"code": "forbidden"}}, id="GraphQLError as is"
        ),
    ],
)
async def test_an_error_the_source_stream_raises_for_the_client_keeps_its_code(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: str,
    expected: dict[str, Any],
) -> None:
    import logging

    from graphql import GraphQLError

    from bast.errors import NotFound

    _, buyer, _ = await team(client)
    boom = object()
    raised: Exception = NotFound("Order not found")
    if error == "graphql":
        raised = GraphQLError("Refused here", extensions={"code": "forbidden"})
    _stream_fails_on(monkeypatch, boom, raised)
    caplog.set_level(logging.ERROR, logger="bast.graphql")
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription { orderCreated { id } }")
        socket.connection.streams[id].put(boom)
        failed = await socket.frame()
        assert failed == {"id": id, "type": "next", "payload": {"data": None, "errors": [expected]}}, failed
        assert await socket.frame() == {"id": id, "type": "complete"}
    assert not [record for record in caplog.records if record.name == "bast.graphql" and record.levelno >= logging.ERROR]


async def test_relation_loads_in_an_event_run_via_websocket(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast import policies
    from bast._context import current_context

    seen: list[str] = []
    original = policies._policies["customers.get"]  # pyright: ignore[reportPrivateUsage]

    def spy(actor: Any, record: Any) -> bool:
        seen.append(current_context().via)
        return original(actor, record)

    monkeypatch.setitem(policies._policies, "customers.get", spy)  # pyright: ignore[reportPrivateUsage]
    owner, buyer, _ = await team(client)
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription { orderCreated { customer { name } } }")
        await place(client, buyer, customer="Bo")
        assert await socket.data(id) == {"orderCreated": {"customer": {"name": "Bo"}}}
    assert seen == ["websocket"]  # the door the event came through, as its re-read
    seen.clear()
    answer = await client.as_user(buyer).graphql("query { orders { items { customer { name } } } }")
    assert answer["data"]["orders"]["items"] == [{"customer": {"name": "Bo"}}]
    assert seen == ["graphql"]  # a query's relations keep the GraphQL door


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
            assert errors[0]["message"].startswith("This event loads more than 1 relations"), errors


async def test_the_depth_limit_applies_through_the_socket(shop: AppFactory) -> None:
    async with shop(graphql_max_depth=1) as client:
        owner, buyer, _ = await team(client)
        async with graphql(client, buyer) as socket:
            id = await socket.subscribe("subscription { orderCreated { customer { name } } }")
            answer = await socket.frame()
            assert answer["type"] == "error" and answer["id"] == id, answer
            assert [error["extensions"]["code"] for error in answer["payload"]] == ["bad_request"]
            assert "exceeds maximum operation depth of 1" in answer["payload"][0]["message"]
            assert not socket.connection.streams
            shallow = await socket.subscribed("subscription { orderCreated { id } }")  # within the limit
            order = await place(client, buyer)
            assert await socket.data(shallow) == {"orderCreated": {"id": order}}


# --- declared events ----------------------------------------------------------------------------------


async def test_a_declared_model_event_is_delivered(client: TestClient) -> None:
    owner, buyer, other = await team(client)
    order, own = await place(client, buyer, "tea"), await place(client, other, "cake")
    async with graphql(client, buyer) as socket, graphql(client, other) as stranger:
        id = await socket.subscribed("subscription { orderApproved { id item customer { name } } }")
        watched = await stranger.subscribed("subscription { orderApproved { id } }")
        await call(client, buyer, "approve_order", order_id=order)
        assert await socket.data(id) == {"orderApproved": {"id": order, "item": "tea", "customer": {"name": "Ada"}}}
        await call(client, other, "approve_order", order_id=own)
        assert await stranger.data(watched) == {"orderApproved": {"id": own}}  # re-read as them, the first was not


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


async def test_a_json_event_checks_its_policy_per_receiver_group_at_delivery(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast import policies

    owner, _, _ = await team(client)
    allowed = {"yes": True}
    original = policies._policies["alerts.read"]  # pyright: ignore[reportPrivateUsage]
    calls: list[Any] = []

    def while_allowed(actor: Any, record: Any) -> bool:
        calls.append(actor)
        return allowed["yes"] and original(actor, record)

    monkeypatch.setitem(policies._policies, "alerts.read", while_allowed)  # pyright: ignore[reportPrivateUsage]
    async with graphql(client, owner) as socket, graphql(client, owner) as again:
        id = await socket.subscribed("subscription { alertsRaised }")
        other = await again.subscribed("subscription { alertsRaised }")
        allowed["yes"] = False  # no role change: nothing re-checks the subscription
        calls.clear()
        await call(client, owner, "raise_alert", text="hidden")
        await until(lambda: bool(calls))  # checked at delivery, and refused
        allowed["yes"] = True
        calls.clear()
        await call(client, owner, "raise_alert", text="shown")
        assert await socket.data(id) == {"alertsRaised": {"text": "shown"}}  # the refused one never came
        assert await again.data(other) == {"alertsRaised": {"text": "shown"}}
    assert len(calls) == 1  # once for the receiver group (one actor, two connections), not per subscriber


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
        # Each event shows the record as it is when delivered (re-read then), and waiting updates of one record
        # coalesce: so an event may already show a later rename, and some may be folded, but never go back.
        seen = [(await socket.data(id))["orderUpdated"]["item"]]
        while seen[-1] != names[-1]:
            seen.append((await socket.data(id))["orderUpdated"]["item"])
        positions = [names.index(name) for name in seen]
        assert positions == sorted(positions), seen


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
            for number in range(3):  # no await between them: the subscription never runs meanwhile
                socket.connection.deliver("gql/event/alerts.raised", None, number)
            assert socket.connection.closing
            with pytest.raises(WebSocketClosed) as closed:
                while True:
                    await socket.frame()
            assert closed.value.code == CloseCode.SLOW_CLIENT == 1013


async def test_a_burst_of_updates_to_one_record_reaches_a_prompt_client(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from bast._context import context, system
    from bast.models import persistence

    original = persistence.load_related

    async def slow(*args: Any, **kwargs: Any) -> Any:  # relation loads slower than the writes come
        await asyncio.sleep(0.01)
        return await original(*args, **kwargs)

    monkeypatch.setattr(persistence, "load_related", slow)

    async with shop(realtime_send_queue=16) as client:
        from tests.apps.subscriptionshop import Order  # the app's models exist only once it is built

        owner, buyer, _ = await team(client)
        order = await place(client, buyer, "v", skus=["A"])
        query = "subscription($id: Int) { orderUpdated(id: $id) { item customer { name } lines { sku } } }"
        async with graphql(client, buyer) as socket:
            id = await socket.subscribed(query, id=order)
            organization = socket.connection.caller.organization_id
            seen: list[str] = []

            async def read() -> None:  # a prompt client: reads every frame as it comes
                while not seen or seen[-1] != "v599":
                    seen.append((await socket.data(id))["orderUpdated"]["item"])

            reader = asyncio.create_task(read())
            for n in range(600):  # one commit, so one publication, each
                async with context(actor=system("burst"), org=organization, label="burst"):
                    record = await Order.find_or_fail(order)
                    record.item = f"v{n}"
                    await record.save()
            await asyncio.wait_for(reader, 30)
            assert not socket.connection.closing  # never closed 1013
            assert seen[-1] == "v599"  # the last event shows the final state
            assert seen == sorted(seen, key=lambda item: int(item[1:]))  # in order, none twice


async def test_a_row_for_an_old_caller_never_replaces_a_waiting_row_for_the_current_one() -> None:
    from types import SimpleNamespace

    from bast._context import Actor
    from bast._graphql_subscriptions import SubscriptionField, SubscriptionStream
    from bast.graphql import _Caller, _Row  # pyright: ignore[reportPrivateUsage]

    def row(record_id: int, caller: _Caller, item: str) -> _Row:
        made = _Row.__new__(_Row)
        made.record, made.caller, made.values, made.loads = SimpleNamespace(id=record_id), caller, {"item": item}, None
        return made

    stream = SubscriptionStream(16)
    stream.field = SubscriptionField(
        name="orderUpdated", key="model/orders/updated", model=None, list_spec=None, get_spec=None, policy=None,
        by_id="optional",
    )
    owner = _Caller(Actor("user", "1", frozenset({"owner"})), 1)
    member = _Caller(Actor("user", "1", frozenset({"member"})), 1)  # the same user after a re-check
    assert stream.put(row(7, member, "new"))  # read for the connection's current caller
    assert stream.put(row(7, owner, "old"))  # read for the caller before the re-check, delivered late
    assert stream.put(row(7, member, "newer"))  # the current caller's own rows still coalesce
    waiting = [await stream.events.get() for _ in range(stream.events.qsize())]
    assert [(value.caller, value.values["item"]) for value in waiting] == [(member, "newer"), (owner, "old")]


async def test_receive_queues_a_graphql_message_only_with_a_subscriber(client: TestClient) -> None:
    owner, buyer, _ = await team(client)
    order = await place(client, buyer)
    realtime = runtime()
    message = {"kind": "graphql", "organization": None, "key": "model/orders/updated", "model": "orders", "id": order}
    await realtime.receive(message)
    assert realtime._inbox.empty()  # pyright: ignore[reportPrivateUsage]
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription($id: Int) { orderUpdated(id: $id) { id } }", id=order)
        organization = socket.connection.caller.organization_id
        await realtime.receive({**message, "organization": organization})  # held under the id-scoped key only
        assert await socket.data(id) == {"orderUpdated": {"id": order}}


# --- one message per commit ----------------------------------------------------------------------


async def test_a_batch_delivers_its_messages_in_order_and_only_in_their_organization(client: TestClient) -> None:
    owner, _, _ = await team(client)
    async with graphql(client, owner) as socket:
        id = await socket.subscribed("subscription { alertsRaised }")
        organization = socket.connection.caller.organization_id
        assert organization is not None

        def alert(org: int | None, data: int) -> dict[str, Any]:
            return {"kind": "graphql", "organization": org, "key": "event/alerts.raised", "data": data}

        await runtime().receive({"kind": "graphql.batch", "messages": [
            alert(organization, 1), alert(organization + 1000, 2), alert(None, 3), alert(organization, 4),
        ]})
        assert [await socket.data(id), await socket.data(id)] == [{"alertsRaised": 1}, {"alertsRaised": 4}]


async def test_a_batch_takes_one_inbox_slot_and_none_without_a_subscriber(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, buyer, _ = await team(client)
    order = await place(client, buyer)
    realtime = runtime()
    held: list[dict[str, Any]] = []

    async def hold(published: dict[str, Any]) -> None:
        held.append(published)

    monkeypatch.setattr(realtime, "deliver", hold)
    update = {"kind": "graphql", "key": "model/orders/updated", "model": "orders", "id": order}
    await realtime.receive({"kind": "graphql.batch", "messages": [{**update, "organization": None}]})
    assert realtime._inbox.empty()  # pyright: ignore[reportPrivateUsage]  # nobody here holds it
    async with graphql(client, buyer) as socket:
        await socket.subscribed("subscription($id: Int) { orderUpdated(id: $id) { id } }", id=order)
        organization = socket.connection.caller.organization_id
        unheld = {"kind": "graphql", "organization": organization, "key": "event/alerts.raised", "data": 1}
        await realtime.receive({"kind": "graphql.batch", "messages": [
            unheld, {**update, "organization": organization}, {**update, "organization": organization},
        ]})
        await until(lambda: len(held) == 1)
        # One slot for the batch, carrying only the messages this process holds a key for.
        assert held == [{"kind": "graphql.batch", "messages": [{**update, "organization": organization}] * 2}]


async def test_a_message_of_a_batch_that_fails_does_not_stop_the_rest(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, _, _ = await team(client)
    realtime = runtime()
    async with graphql(client, owner) as socket:
        id = await socket.subscribed("subscription { alertsRaised }")
        organization = socket.connection.caller.organization_id
        original = realtime._deliver_graphql  # pyright: ignore[reportPrivateUsage]

        async def fail_first(published: dict[str, Any]) -> None:
            if published.get("data") == "bad":
                raise RuntimeError("boom")
            await original(published)

        monkeypatch.setattr(realtime, "_deliver_graphql", fail_first)
        alert = {"kind": "graphql", "organization": organization, "key": "event/alerts.raised"}
        await realtime.deliver({"kind": "graphql.batch", "messages": [{**alert, "data": "bad"}, {**alert, "data": "ok"}]})
        assert await socket.data(id) == {"alertsRaised": "ok"}


async def test_saves_in_one_action_reach_a_subscriber_from_one_message(client: TestClient) -> None:
    owner, buyer, _ = await team(client)
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription { orderCreated { item lines { sku } } }")
        await call(client, buyer, "place_order", item="tea", skus=["a", "b"])
        assert await socket.data(id) == {"orderCreated": {"item": "tea", "lines": [{"sku": "a"}, {"sku": "b"}]}}


async def test_a_batch_keeps_only_well_formed_subscription_messages(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, _, _ = await team(client)
    realtime = runtime()
    held: list[dict[str, Any]] = []

    async def hold(published: dict[str, Any]) -> None:
        held.append(published)

    monkeypatch.setattr(realtime, "deliver", hold)
    async with graphql(client, owner) as socket:
        await socket.subscribed("subscription { alertsRaised }")
        organization = socket.connection.caller.organization_id
        alert = {"kind": "graphql", "organization": organization, "key": "event/alerts.raised", "data": 1}
        # Not a subscription message, though this process holds its "channel": never delivered as one.
        topic = {"kind": "topic", "organization": organization, "channel": "gql/event/alerts.raised", "event": "x"}
        await realtime.receive({"kind": "graphql.batch", "messages": ["junk", None, topic, alert]})
        await until(lambda: len(held) == 1)
        assert held == [{"kind": "graphql.batch", "messages": [alert]}]


async def test_a_commit_split_into_several_messages_reaches_a_subscriber_whole_and_in_order(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast import subscriptions
    from bast._context import context, system

    monkeypatch.setattr(subscriptions, "MESSAGES_PER_PUBLISH", 3)
    owner, _, _ = await team(client)
    async with graphql(client, owner) as socket:
        id = await socket.subscribed("subscription { alertsRaised }")
        async with context(actor=system("t"), org=socket.connection.caller.organization_id, label="t") as ctx:
            for n in range(8):
                ctx.emit("alerts.raised", n)  # three broker messages: 3, 3 and 2
        assert [(await socket.data(id))["alertsRaised"] for _ in range(8)] == list(range(8))


async def test_each_subscriber_gets_only_what_it_may_read_from_one_batch(client: TestClient) -> None:
    from bast._context import context, system
    from tests.apps.subscriptionshop import Customer, Order

    owner, buyer, other = await team(client)
    async with graphql(client, owner) as boss, graphql(client, other) as member:
        everything = await boss.subscribed("subscription { orderCreated { id ownerId } }")
        own = await member.subscribed("subscription { orderCreated { id ownerId } }")
        async with context(actor=system("t"), org=boss.connection.caller.organization_id, label="t"):
            customer = Customer(name="Ada")
            await customer.save()
            orders = [Order(item=item, owner_id=user.id, customer_id=customer.id) for item, user in
                      (("a", buyer), ("b", other), ("c", buyer), ("d", other))]
            for order in orders:
                await order.save()  # one commit: one message with four entries
        assert [(await boss.data(everything))["orderCreated"]["id"] for _ in orders] == [o.id for o in orders]
        # The member's list scope hides the buyer's orders: had one reached it, it would come first.
        assert [(await member.data(own))["orderCreated"] for _ in range(2)] == [
            {"id": orders[1].id, "ownerId": other.id}, {"id": orders[3].id, "ownerId": other.id},
        ]



async def test_the_inbox_bound_counts_each_entry_of_a_batch(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from bast.realtime import runtime as runtime_module

    owner, _, _ = await team(client)
    realtime = runtime()
    monkeypatch.setattr(runtime_module, "_INBOX_SIZE", 5)
    release = asyncio.Event()
    delivered: list[int] = []

    async def slow(published: dict[str, Any]) -> None:
        await release.wait()
        delivered.append(len(published["messages"]))

    monkeypatch.setattr(realtime, "deliver", slow)
    async with graphql(client, owner) as socket:
        await socket.subscribed("subscription { alertsRaised }")
        organization = socket.connection.caller.organization_id
        alert = {"kind": "graphql", "organization": organization, "key": "event/alerts.raised", "data": 1}
        await realtime.receive({"kind": "graphql.batch", "messages": [alert] * 3})
        await realtime.receive({"kind": "graphql.batch", "messages": [alert] * 3})  # 6 > 5: dropped whole
        await realtime.receive({"kind": "graphql.batch", "messages": [alert] * 2})  # 5: kept
        assert "3 were dropped" in caplog.text
        release.set()
        await until(lambda: delivered == [3, 2])
        await until(lambda: realtime._waiting == 0)  # pyright: ignore[reportPrivateUsage]
        await realtime.receive({"kind": "graphql.batch", "messages": [alert] * 5})  # room again once delivered
        await until(lambda: delivered == [3, 2, 5])


async def test_a_batch_received_is_cut_to_what_one_sender_message_holds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from bast import subscriptions

    owner, _, _ = await team(client)
    realtime = runtime()
    monkeypatch.setattr(subscriptions, "MESSAGES_PER_PUBLISH", 2)
    monkeypatch.setattr("bast.realtime.runtime.MESSAGES_PER_PUBLISH", 2)
    held: list[dict[str, Any]] = []

    async def hold(published: dict[str, Any]) -> None:
        held.append(published)

    monkeypatch.setattr(realtime, "deliver", hold)
    async with graphql(client, owner) as socket:
        await socket.subscribed("subscription { alertsRaised }")
        organization = socket.connection.caller.organization_id
        alerts = [{"kind": "graphql", "organization": organization, "key": "event/alerts.raised", "data": n} for n in range(4)]
        await realtime.receive({"kind": "graphql.batch", "messages": alerts})
        await until(lambda: len(held) == 1)
        assert held[0]["messages"] == alerts[:2]
        assert "cut to 2" in caplog.text


# --- a value past its scalar's range ----------------------------------------------------------------


async def test_an_int_past_32_bits_fails_its_field_by_name(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    """An event whose `Int` field holds a value GraphQL's `Int` cannot represent fails that field as the named
    `internal_error` (`Order.ownerId`), as over HTTP: the value is in neither the frame nor the log."""
    owner, buyer, _ = await team(client)
    order = await place(client, buyer, "tea")
    async with graphql(client, owner) as socket:
        id = await socket.subscribed("subscription { orderUpdated { id ownerId } }")
        with caplog.at_level(logging.WARNING, logger="bast.graphql"):
            await call(client, owner, "reassign_order", order_id=order, owner_id=2**40)
            received = await socket.frame()
    assert received["type"] == "next" and received["id"] == id, received
    (error,) = received["payload"]["errors"]
    assert error["extensions"]["code"] == "internal_error"
    assert error["message"] == "The value of Order.ownerId does not fit Int"
    assert str(2**40) not in str(received)
    assert "Order.ownerId" in caplog.text
    assert str(2**40) not in caplog.text


async def test_each_event_past_32_bits_logs_one_warning(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    """The field under 50 aliases, over two events: each event's frame names the field, and each event logs one
    warning (`_Schema.process_errors` runs once per event), never one per alias."""
    owner, buyer, _ = await team(client)
    order = await place(client, buyer, "tea")
    aliases = " ".join(f"o{n}: ownerId" for n in range(50))
    async with graphql(client, owner) as socket:
        await socket.subscribed(f"subscription {{ orderUpdated {{ id {aliases} }} }}")
        with caplog.at_level(logging.WARNING, logger="bast.graphql"):
            caplog.clear()
            frames: list[dict[str, Any]] = []
            for owner_id in (2**40, 2**41):
                await call(client, owner, "reassign_order", order_id=order, owner_id=owner_id)
                frames.append(await socket.frame())
    for received in frames:
        (error,) = received["payload"]["errors"]  # the field is non-null: its first error ends the event's data
        assert error["message"] == "The value of Order.ownerId does not fit Int"
    assert str(2**40) not in str(frames) and str(2**41) not in str(frames)
    warnings = [record.getMessage() for record in caplog.records if "does not fit" in record.getMessage()]
    assert warnings == ["The value of Order.ownerId does not fit Int"] * 2
