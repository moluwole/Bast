"""REST with public ids: every record is named by its UUID, and no primary key is ever answered."""

import base64
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from bast import Bast
from tests.support.public_ids import every_pk, http_client, ints_in, make_member, make_order, public_shop, uid


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bast]:
    async with public_shop(tmp_path) as built:
        yield built


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with http_client(app) as c:
        yield c


NOT_FOUND = {"error": {"code": "not_found", "message": "Not found", "details": None}}


async def test_crud_round_trips_with_the_uuid_only(client: httpx.AsyncClient) -> None:
    member = await make_member("owner@shop.io")
    created = await client.post("/api/customers", json={"name": "Ada", "email": "ada@x.io"}, headers=member.headers)
    assert created.status_code == 201, created.text
    body = created.json()
    ada = body["id"]
    assert isinstance(ada, str) and len(ada) == 36
    assert body["organization_id"] == member.org_uid
    assert "uid" not in body

    bob = (await client.post("/api/customers", json={"name": "Bob", "email": "b@x.io"}, headers=member.headers)).json()["id"]
    page = (await client.get("/api/customers", params={"first": "1"}, headers=member.headers)).json()
    assert [c["id"] for c in page["items"]] == [ada]
    rest = (await client.get("/api/customers", params={"first": "1", "after": page["next_cursor"]}, headers=member.headers)).json()
    assert [c["id"] for c in rest["items"]] == [bob]

    fetched = await client.get(f"/api/customers/{ada}", headers=member.headers)
    assert fetched.status_code == 200 and fetched.json()["name"] == "Ada"
    updated = await client.patch(f"/api/customers/{ada}", json={"nickname": "A"}, headers=member.headers)
    assert updated.status_code == 200 and updated.json()["nickname"] == "A" and updated.json()["id"] == ada
    deleted = await client.delete(f"/api/customers/{ada}", headers=member.headers)
    assert deleted.status_code == 204
    assert (await client.get(f"/api/customers/{ada}", headers=member.headers)).status_code == 404

    pks = await every_pk()
    for response in (created, fetched, updated):
        assert not ints_in(response.json()) & pks


async def test_a_guessed_integer_id_is_not_found(client: httpx.AsyncClient) -> None:
    member = await make_member("owner@shop.io")
    customer, order = await make_order(member)
    for path in (f"/api/customers/{customer.id}", f"/api/orders/{order.id}"):
        response = await client.get(path, headers=member.headers)
        assert (response.status_code, response.json()) == (404, NOT_FOUND)
    response = await client.post(f"/api/orders/{order.id}/approve", json={}, headers=member.headers)
    assert (response.status_code, response.json()) == (404, NOT_FOUND)


async def test_another_organizations_uuid_is_the_same_not_found(client: httpx.AsyncClient) -> None:
    member = await make_member("owner@shop.io")
    other = await make_member("other@shop.io")
    customer, _ = await make_order(other)
    response = await client.get(f"/api/customers/{uid(customer)}", headers=member.headers)
    unknown = await client.get("/api/customers/00000000-0000-4000-8000-000000000000", headers=member.headers)
    assert response.status_code == unknown.status_code == 404
    assert response.json() == unknown.json()


async def test_a_record_action_and_relations_take_the_uuid(client: httpx.AsyncClient) -> None:
    member = await make_member("owner@shop.io")
    customer, order = await make_order(member)
    checked_out = await client.post(f"/api/customers/{uid(customer)}/checkout", json={"total": "3.00"}, headers=member.headers)
    assert checked_out.status_code == 200, checked_out.text
    assert checked_out.json()["customer_id"] == uid(customer)
    approved = await client.post(f"/api/orders/{uid(order)}/approve", json={}, headers=member.headers)
    assert approved.status_code == 200, approved.text
    assert approved.json()["id"] == uid(order) and approved.json()["status"] == "approved"
    listed = await client.get("/api/orders", params={"customer_id": uid(customer)}, headers=member.headers)
    assert listed.status_code == 200, listed.text
    assert {o["customer_id"] for o in listed.json()["items"]} == {uid(customer)}
    assert len(listed.json()["items"]) == 2
    nobody = await client.get("/api/orders", params={"customer_id": "00000000-0000-4000-8000-000000000000"}, headers=member.headers)
    assert nobody.status_code == 200 and nobody.json()["items"] == []
    pks = await every_pk()
    for response in (checked_out, approved, listed):
        assert not ints_in(response.json()) & pks


async def test_a_relation_input_takes_the_targets_uuid(client: httpx.AsyncClient) -> None:
    member = await make_member("owner@shop.io")
    other = await make_member("other@shop.io")
    theirs, _ = await make_order(other)
    # Customer has no belongs-to; Order's create is not exposed: the relation input is checked on a
    # model that has one in test_public_id_inputs. Here: the record parameter refuses another tenant's.
    response = await client.post(f"/api/customers/{uid(theirs)}/checkout", json={"total": "1.00"}, headers=member.headers)
    assert response.status_code == 404


async def test_the_list_cursor_shows_no_primary_key(client: httpx.AsyncClient) -> None:
    member = await make_member("owner@shop.io")
    for _ in range(2):
        await make_order(member)
    cursor = (await client.get("/api/customers", params={"first": "1"}, headers=member.headers)).json()["next_cursor"]
    raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
    assert b'"id"' not in raw
    forged = base64.urlsafe_b64encode(b'{"id":1}').decode().rstrip("=")
    refused = await client.get("/api/customers", params={"after": forged}, headers=member.headers)
    assert refused.status_code == 422
    assert refused.json()["error"]["details"] == {"after": [{"code": "invalid_cursor", "message": "Invalid cursor"}]}


async def test_the_organization_header_takes_the_public_id_and_refuses_the_integer(client: httpx.AsyncClient) -> None:
    member = await make_member("owner@shop.io")
    by_int = await client.get("/api/customers", headers={**member.headers, "X-Organization": str(member.org.id)})
    assert by_int.status_code == 422
    assert by_int.json()["error"]["details"] == {"X-Organization": [{"code": "not_an_organization_id", "message": "Must be an organization id"}]}
    other = await make_member("other@shop.io")
    theirs = await client.get("/api/customers", headers={**member.headers, "X-Organization": other.org_uid})
    unknown = await client.get("/api/customers", headers={**member.headers, "X-Organization": "00000000-0000-4000-8000-000000000000"})
    assert theirs.status_code == unknown.status_code == 403
    assert theirs.json() == unknown.json()
