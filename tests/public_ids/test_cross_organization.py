"""A member of organization A who names organization B's record by its public id is told what an unknown id is
told, on every door: the same code and the same message, so nothing says the record exists (ticket 17tnw2bu6zd:
the public id is unique across the whole table, so the lookup finds B's row and the organization scope, not the
key, must hide it). Each door is compared with a random UUID that names nothing, and B's own member is given the
record for the same id, so the not-found is the scope's doing, not a malformed id. A relation input and a list
filter that name B's record behave as for an unknown id too."""

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from bast import Bast
from bast._context import context
from bast.testing import TestClient
from tests.conftest import ALL_FEATURES
from tests.public_ids.test_mcp import _define_tools  # pyright: ignore[reportPrivateUsage]
from tests.public_ids.test_realtime import FEATURES, SHOP, _place  # pyright: ignore[reportPrivateUsage]
from tests.subscriptions.support import graphql, team
from tests.support.mcp import body, error, mcp_client, running
from tests.support.public_ids import SYSTEM, Member, http_client, make_member, make_order, public_shop, uid

RELATIONS = "tests.apps.crossorg_relations"


@pytest.fixture
async def shop(tmp_path: Path) -> AsyncIterator[Bast]:
    async with public_shop(tmp_path) as built:
        yield built


@pytest.fixture
async def client(shop: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with http_client(shop) as c:
        yield c


@pytest.fixture
async def relations(tmp_path: Path, fresh_process: None) -> AsyncIterator[httpx.AsyncClient]:
    async with public_shop(tmp_path, module=RELATIONS) as app, http_client(app) as c:
        yield c


@pytest.fixture
async def tool_app(tmp_path: Path) -> AsyncIterator[Bast]:
    _define_tools()
    async with public_shop(tmp_path, (*ALL_FEATURES, "mcp")) as built, running(built):
        yield built


@pytest.fixture
async def realtime(tmp_path: Path, fresh_process: None) -> AsyncIterator[TestClient]:
    async with (
        public_shop(tmp_path, FEATURES, module=SHOP, realtime_broker="memory", rate_limit_store="memory") as app,
        TestClient(app) as running_client,
    ):
        yield running_client


async def test_rest_is_the_plain_not_found(client: httpx.AsyncClient) -> None:
    member = await make_member("owner@shop.io")
    other = await make_member("other@shop.io")
    _, theirs = await make_order(other)
    foreign = await client.get(f"/api/orders/{uid(theirs)}", headers=member.headers)
    unknown = await client.get(f"/api/orders/{uuid4()}", headers=member.headers)
    assert foreign.status_code == unknown.status_code == 404
    assert foreign.json() == unknown.json()
    assert foreign.json()["error"]["code"] == "not_found"
    own = await client.get(f"/api/orders/{uid(theirs)}", headers=other.headers)
    assert own.status_code == 200 and own.json()["id"] == uid(theirs), own.text


async def test_graphql_query_is_the_plain_not_found(client: httpx.AsyncClient) -> None:
    member = await make_member("owner@shop.io")
    other = await make_member("other@shop.io")
    _, theirs = await make_order(other)
    query = "query($id: ID!) { order(id: $id) { id } }"
    answers: list[tuple[str, str]] = []
    for named in (uid(theirs), str(uuid4())):
        response = await client.post("/graphql", json={"query": query, "variables": {"id": named}}, headers=member.headers)
        assert response.status_code == 200, response.text
        (failure,) = response.json()["errors"]
        answers.append((failure["extensions"]["code"], failure["message"]))
    assert answers[0] == answers[1]
    assert answers[0][0] == "not_found"
    own = await client.post("/graphql", json={"query": query, "variables": {"id": uid(theirs)}}, headers=other.headers)
    assert own.json() == {"data": {"order": {"id": uid(theirs)}}}, own.text


async def test_mcp_tool_is_the_plain_not_found(tool_app: Bast) -> None:
    member = await make_member("owner@shop.io")
    other = await make_member("other@shop.io")
    _, theirs = await make_order(other)
    async with mcp_client(tool_app, member.headers) as session:
        foreign = error(await session.call_tool("tool_peek_order", {"order_id": uid(theirs)}))
        unknown = error(await session.call_tool("tool_peek_order", {"order_id": str(uuid4())}))
    assert foreign == unknown
    assert foreign["code"] == "not_found"
    async with mcp_client(tool_app, other.headers) as session:
        own = await session.call_tool("tool_peek_order", {"order_id": uid(theirs)})
    assert own.is_error is False and body(own)["id"] == uid(theirs), body(own)


async def test_a_realtime_record_channel_is_the_plain_not_found(realtime: TestClient) -> None:
    owner, _, _ = await team(realtime, "First")
    stranger, _, _ = await team(realtime, "Second")
    theirs = await _place(realtime, owner)
    async with realtime.as_user(stranger).websocket() as ws:
        foreign = await ws.subscribe(f"orders.{theirs}")
        unknown = await ws.subscribe(f"orders.{uuid4()}")
    assert foreign["type"] == unknown["type"] == "error"
    assert foreign["error"] == unknown["error"]
    assert foreign["error"]["code"] == "not_found"
    async with realtime.as_user(owner).websocket() as ws:
        assert (await ws.subscribe(f"orders.{theirs}"))["type"] == "subscribed"


async def test_a_graphql_subscription_is_the_plain_not_found(realtime: TestClient) -> None:
    _, buyer, _ = await team(realtime, "First")
    stranger, _, _ = await team(realtime, "Second")
    theirs = await _place(realtime, buyer)
    query = "subscription($id: ID!) { orderDeleted(id: $id) }"
    answers: list[tuple[str, str]] = []
    for named in (theirs, str(uuid4())):
        async with graphql(realtime, stranger) as socket:
            subscription = await socket.subscribe(query, id=named)
            refused = await socket.frame()
            assert refused["type"] == "next" and refused["payload"]["data"] is None, refused
            (failure,) = refused["payload"]["errors"]
            answers.append((failure["extensions"]["code"], failure["message"]))
            assert await socket.frame() == {"id": subscription, "type": "complete"}
    assert answers[0] == answers[1]
    assert answers[0][0] == "not_found"
    async with graphql(realtime, buyer) as socket:
        await socket.subscribed(query, id=theirs)  # B's own member: the check passes, the subscription is held


async def _rack(member: Member, label: str) -> str:
    """A rack in `member`'s organization: its public id."""
    rack = sys.modules[RELATIONS].Rack(label=label)
    async with context(actor=SYSTEM, org=member.org.id):
        await rack.save()
    return uid(rack)


async def test_a_relation_input_naming_another_organizations_record_is_the_unknown_id(
    relations: httpx.AsyncClient,
) -> None:
    member = await make_member("owner@shop.io")
    other = await make_member("other@shop.io")
    theirs = await _rack(other, "theirs")
    created = {"title": "Mine", "rack_id": await _rack(member, "mine")}
    mine = await relations.post("/api/crates", json=created, headers=member.headers)
    assert mine.status_code == 201, mine.text
    for method, path in (("POST", "/api/crates"), ("PATCH", f"/api/crates/{mine.json()['id']}")):
        foreign, unknown = [
            await relations.request(method, path, json={"title": "Moved", "rack_id": named}, headers=member.headers)
            for named in (theirs, str(uuid4()))
        ]
        assert foreign.status_code == unknown.status_code == 422, (method, foreign.text)
        assert foreign.json() == unknown.json(), method
        assert foreign.json()["error"]["details"] == {"rack_id": [{"code": "not_found", "message": "No Rack with this id"}]}, foreign.text
    own = await relations.post("/api/crates", json={"title": "Theirs", "rack_id": theirs}, headers=other.headers)
    assert own.status_code == 201 and own.json()["rack_id"] == theirs, own.text


async def test_a_list_filter_naming_another_organizations_record_is_the_unknown_id(client: httpx.AsyncClient) -> None:
    member = await make_member("owner@shop.io")
    other = await make_member("other@shop.io")
    await make_order(member)
    theirs, their_order = await make_order(other)
    foreign = await client.get("/api/orders", params={"customer_id": uid(theirs)}, headers=member.headers)
    unknown = await client.get("/api/orders", params={"customer_id": str(uuid4())}, headers=member.headers)
    assert foreign.status_code == unknown.status_code == 200, foreign.text
    assert foreign.json() == unknown.json()
    assert foreign.json()["items"] == []
    own = await client.get("/api/orders", params={"customer_id": uid(theirs)}, headers=other.headers)
    assert [order["id"] for order in own.json()["items"]] == [uid(their_order)], own.text
