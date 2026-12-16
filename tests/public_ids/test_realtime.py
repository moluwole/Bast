"""Realtime with public ids: record channels are `<plural>.<public id>`, GraphQL subscriptions take and answer
the public id, the handshakes name the organization by it, and no primary key is ever sent."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import realtime
from bast._context import context, system
from bast.testing import TestClient
from tests.subscriptions.support import call, graphql, team
from tests.support.public_ids import every_pk, ints_in, public_shop

SHOP = "tests.apps.subscriptionshop"
FEATURES = ("database", "auth", "organizations", "audit", "realtime")
SYSTEM = system("test")


@pytest.fixture
async def client(tmp_path: Path, fresh_process: None) -> AsyncIterator[TestClient]:
    async with (
        public_shop(tmp_path, FEATURES, module=SHOP, realtime_broker="memory", rate_limit_store="memory") as app,
        TestClient(app) as running,
    ):
        yield running


async def _place(client: TestClient, user: Any, item: str = "tea") -> str:
    placed = (await client.as_user(user).call("place_order", {"item": item})).ok()
    assert isinstance(placed["id"], str) and len(placed["id"]) == 36
    return placed["id"]


async def _record(public: str) -> Any:
    """The order named `public`, read in its own organization."""
    from sqlalchemy import select

    from tests.apps.subscriptionshop import Order

    table = Order.__table__
    async with context(actor=SYSTEM, org=None) as ctx:
        organization = (await ctx.session.execute(select(table.c.organization_id).where(table.c.uid == public))).scalar_one()
    async with context(actor=SYSTEM, org=organization):
        found = await Order.find_by_public_id(public)
    assert found is not None
    return found


def _without_owner(value: dict[str, Any]) -> dict[str, Any]:
    """`value` without the shop's `owner_id`: a plain integer column the app itself declares, not a relation."""
    return {name: item for name, item in value.items() if name != "owner_id"}


def _code(answer: dict[str, Any]) -> str:
    assert answer["type"] == "error", answer
    return answer["error"]["code"]


async def test_ready_names_the_caller_and_organization_by_public_id(client: TestClient) -> None:
    owner, _, _ = await team(client)
    async with client.as_user(owner).websocket() as ws:
        ready = ws.ready
    assert ready is not None
    assert isinstance(ready["organization"], str) and len(ready["organization"]) == 36
    assert isinstance(ready["actor"]["id"], str) and len(ready["actor"]["id"]) == 36
    async with client.as_user(owner).graphql_socket() as ws:
        ack = ws.ack
    assert ack is not None
    assert ack["payload"]["organization"] == ready["organization"]
    assert ack["payload"]["actor"]["id"] == ready["actor"]["id"]
    assert not ints_in([ready, ack]) & await every_pk()


async def test_an_integer_organization_is_refused_at_the_handshake(client: TestClient) -> None:
    owner, _, _ = await team(client)
    token = await client.as_user(owner).websocket_token()
    async with client.websocket(authenticate=False) as ws:
        answer = await ws.auth(token=token, organization=1)
    assert answer["type"] == "error" and answer["error"]["code"] == "bad_request"


async def test_a_record_channel_is_named_by_the_public_id(client: TestClient) -> None:
    owner, _, _ = await team(client)
    public = await _place(client, owner)
    order = await _record(public)
    async with client.as_user(owner).websocket() as ws:
        assert _code(await ws.subscribe(f"orders.{order.id}")) == "not_found"  # the integer names nothing
        assert _code(await ws.subscribe(f"orders.{public.upper()}")) == "not_found"  # one name per record
        assert (await ws.subscribe(f"orders.{public}"))["type"] == "subscribed"
        async with context(actor=SYSTEM, org=order.organization_id):
            realtime.publish_record(order)
        pushed = await ws.next_message()
        assert pushed["channel"] == f"orders.{public}" and pushed["data"]["id"] == public
        async with context(actor=SYSTEM, org=order.organization_id):
            realtime.publish_record(order, event="deleted")
        deleted = await ws.next_message()
        assert deleted["data"] == {"id": public}
    assert not ints_in([_without_owner(pushed["data"]), deleted]) & await every_pk()


async def test_another_organizations_record_channel_is_not_found(client: TestClient) -> None:
    owner, _, _ = await team(client, "First")
    stranger, _, _ = await team(client, "Second")
    public = await _place(client, owner)
    async with client.as_user(stranger).websocket() as ws:
        foreign = await ws.subscribe(f"orders.{public}")
        unknown = await ws.subscribe("orders.00000000-0000-4000-8000-000000000000")
    assert _code(foreign) == _code(unknown) == "not_found"
    assert foreign["error"] == unknown["error"]


async def test_graphql_subscriptions_take_and_answer_the_public_id(client: TestClient) -> None:
    owner, buyer, _ = await team(client)
    mine = await _place(client, buyer)
    updated = "subscription($id: ID) { orderUpdated(id: $id) { id item customerId } }"
    deleted = "subscription($id: ID!) { orderDeleted(id: $id) }"
    async with graphql(client, buyer) as socket, graphql(client, owner) as boss:
        watching = await socket.subscribed(updated, id=mine)
        gone = await boss.subscribed(deleted, id=mine)
        await call(client, buyer, "rename_order", order_id=mine, item="coffee")
        renamed = await socket.data(watching)
        assert renamed["orderUpdated"]["id"] == mine and renamed["orderUpdated"]["item"] == "coffee"
        await call(client, owner, "cancel_order", order_id=mine)
        assert await boss.data(gone) == {"orderDeleted": mine}
    assert not ints_in(renamed) & await every_pk()


async def test_graphql_subscription_refuses_an_integer_and_a_foreign_id(client: TestClient) -> None:
    owner, buyer, _ = await team(client, "First")
    stranger, _, _ = await team(client, "Second")
    mine = await _place(client, buyer)
    order = await _record(mine)
    query = "subscription($id: ID!) { orderDeleted(id: $id) }"
    refusals: list[Any] = []
    for user, named in ((buyer, str(order.id)), (stranger, mine), (stranger, "00000000-0000-4000-8000-000000000000")):
        async with graphql(client, user) as socket:
            id = await socket.subscribe(query, id=named)
            refused = await socket.frame()
            assert refused["type"] == "next" and refused["payload"]["data"] is None, refused
            refusals.append(refused["payload"]["errors"][0]["extensions"]["code"])
            assert await socket.frame() == {"id": id, "type": "complete"}
    assert refusals == ["not_found"] * 3
