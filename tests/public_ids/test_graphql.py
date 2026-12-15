"""GraphQL with public ids: `id` is an `ID` holding the UUID, every argument naming a record takes it, and
no primary key is ever answered."""

from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from bast import Bast
from bast._context import context
from tests.support.public_ids import SYSTEM, every_pk, http_client, ints_in, make_member, make_order, public_shop, uid
from tests.support.shop_models import OrderItem


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bast]:
    async with public_shop(tmp_path) as built:
        yield built


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with http_client(app) as c:
        yield c


async def gql(client: httpx.AsyncClient, query: str, headers: dict[str, str], **variables: Any) -> dict[str, Any]:
    response = await client.post("/graphql", json={"query": query, "variables": variables}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def codes(body: dict[str, Any]) -> list[str]:
    return [error["extensions"]["code"] for error in body.get("errors") or []]


async def test_the_schema_types_ids_as_id(client: httpx.AsyncClient) -> None:
    member = await make_member("owner@shop.io")
    body = await gql(
        client,
        '{ __type(name: "Order") { fields { name type { name ofType { name } } } } '
        'q: __type(name: "Query") { fields { name args { name type { name ofType { name } } } } } }',
        member.headers,
    )
    fields = {f["name"]: f["type"]["name"] or f["type"]["ofType"]["name"] for f in body["data"]["__type"]["fields"]}
    assert fields["id"] == "ID" and fields["customerId"] == "ID" and fields["organizationId"] == "ID"
    order_args = next(f["args"] for f in body["data"]["q"]["fields"] if f["name"] == "order")
    assert [(a["name"], a["type"]["name"] or a["type"]["ofType"]["name"]) for a in order_args] == [("id", "ID")]


async def test_crud_and_a_record_action_round_trip_with_the_uuid_only(client: httpx.AsyncClient) -> None:
    member = await make_member("owner@shop.io")
    created = await gql(client, 'mutation { createCustomer(name: "Ada", email: "a@x.io") { id name organizationId } }', member.headers)
    ada = created["data"]["createCustomer"]["id"]
    assert len(ada) == 36 and created["data"]["createCustomer"]["organizationId"] == member.org_uid
    await gql(client, 'mutation { createCustomer(name: "Bob", email: "b@x.io") { id } }', member.headers)
    page = await gql(client, "{ customers(first: 1) { items { id } nextCursor } }", member.headers)
    assert [c["id"] for c in page["data"]["customers"]["items"]] == [ada]
    rest = await gql(
        client, "query($after: String) { customers(first: 1, after: $after) { items { name } } }", member.headers,
        after=page["data"]["customers"]["nextCursor"],
    )
    assert [c["name"] for c in rest["data"]["customers"]["items"]] == ["Bob"]
    got = await gql(client, "query($id: ID!) { customer(id: $id) { id name } }", member.headers, id=ada)
    assert got["data"]["customer"] == {"id": ada, "name": "Ada"}
    updated = await gql(client, 'mutation($id: ID!) { updateCustomer(id: $id, nickname: "A") { id nickname } }', member.headers, id=ada)
    assert updated["data"]["updateCustomer"] == {"id": ada, "nickname": "A"}

    customer, order = await make_order(member)
    approved = await gql(
        client, "mutation($id: ID!) { approveOrder(orderId: $id) { id status customerId customer { id name } } }",
        member.headers, id=uid(order),
    )
    assert approved["data"]["approveOrder"] == {
        "id": uid(order), "status": "approved", "customerId": uid(customer), "customer": {"id": uid(customer), "name": "Ada"},
    }
    async with context(actor=SYSTEM, org=member.org.id):
        await OrderItem(order_id=order.id, sku="x", quantity=1, unit_price=Decimal("1")).save()
    nested = await gql(
        client, "query($id: ID!) { order(id: $id) { items { sku orderId order { id } } } }", member.headers, id=uid(order)
    )
    assert nested["data"]["order"]["items"] == [{"sku": "x", "orderId": uid(order), "order": {"id": uid(order)}}]
    deleted = await gql(client, "mutation($id: ID!) { deleteCustomer(id: $id) }", member.headers, id=ada)
    assert deleted["data"] == {"deleteCustomer": True} and "errors" not in deleted
    pks = await every_pk()
    for body in (created, page, got, updated, approved, nested):
        assert "errors" not in body, body
        assert not ints_in(body["data"]) & pks


async def test_a_guessed_integer_or_another_organizations_uuid_is_not_found(client: httpx.AsyncClient) -> None:
    member = await make_member("owner@shop.io")
    other = await make_member("other@shop.io")
    customer, order = await make_order(member)
    theirs, _ = await make_order(other)
    by_int = await gql(client, "query($id: ID!) { customer(id: $id) { id } }", member.headers, id=str(customer.id))
    assert codes(by_int) == ["validation_error"]
    as_int = await gql(client, "query { customer(id: %d) { id } }" % customer.id, member.headers)
    assert codes(as_int) == ["validation_error"]
    foreign = await gql(client, "query($id: ID!) { customer(id: $id) { id } }", member.headers, id=uid(theirs))
    unknown = await gql(client, "query($id: ID!) { customer(id: $id) { id } }", member.headers, id="00000000-0000-4000-8000-000000000000")
    assert codes(foreign) == codes(unknown) == ["not_found"]
    assert foreign["errors"][0]["message"] == unknown["errors"][0]["message"]
    approve = await gql(client, "mutation($id: ID!) { approveOrder(orderId: $id) { id } }", member.headers, id=str(order.id))
    assert codes(approve) == ["validation_error"]
    assert approve["errors"][0]["extensions"]["details"] == [
        {"type": "uuid_parsing", "loc": ["order_id"], "msg": "Input should be a valid Order id (a UUID)"}
    ]


def _flipped(cursor: str) -> str:
    """`cursor` with one bit changed: no longer what the server sealed."""
    from tests.support.public_ids import tampered

    return tampered(cursor)


async def test_a_tampered_or_foreign_cursor_is_refused(client: httpx.AsyncClient) -> None:
    member = await make_member("owner@shop.io")
    for _ in range(2):
        await make_order(member)
    page = await gql(client, "{ customers(first: 1) { nextCursor } }", member.headers)
    orders = await gql(client, "{ orders(first: 1) { nextCursor } }", member.headers)
    cursor, other_model = page["data"]["customers"]["nextCursor"], orders["data"]["orders"]["nextCursor"]
    query = "query($after: String) { customers(first: 1, after: $after) { items { id } } }"
    for after in (_flipped(cursor), other_model, "1", "zz", "x" * 5000):
        refused = await gql(client, query, member.headers, after=after)
        assert codes(refused) == ["validation_error"], (after[:20], refused)
        assert refused["errors"][0]["message"] == "Invalid cursor"
