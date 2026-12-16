"""A member of organization A who names organization B's record by its public id is told what an unknown id is
told, on every door: the same code and the same message, so nothing says the record exists (ticket 17tnw2bu6zd:
the public id is unique across the whole table, so the lookup finds B's row and the organization scope, not the
key, must hide it). Each door is compared with a random UUID that names nothing."""

from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from bast import Bast
from bast.testing import TestClient
from tests.conftest import ALL_FEATURES
from tests.public_ids.test_mcp import _define_tools  # pyright: ignore[reportPrivateUsage]
from tests.public_ids.test_realtime import FEATURES, SHOP, _place  # pyright: ignore[reportPrivateUsage]
from tests.subscriptions.support import graphql, team
from tests.support.mcp import error, mcp_client, running
from tests.support.public_ids import http_client, make_member, make_order, public_shop, uid


@pytest.fixture
async def shop(tmp_path: Path) -> AsyncIterator[Bast]:
    async with public_shop(tmp_path) as built:
        yield built


@pytest.fixture
async def client(shop: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with http_client(shop) as c:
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


async def test_graphql_query_is_the_plain_not_found(client: httpx.AsyncClient) -> None:
    member = await make_member("owner@shop.io")
    other = await make_member("other@shop.io")
    _, theirs = await make_order(other)
    query = "query($id: ID!) { order(id: $id) { id } }"
    answers = []
    for named in (uid(theirs), str(uuid4())):
        response = await client.post("/graphql", json={"query": query, "variables": {"id": named}}, headers=member.headers)
        assert response.status_code == 200, response.text
        (failure,) = response.json()["errors"]
        answers.append((failure["extensions"]["code"], failure["message"]))
    assert answers[0] == answers[1]
    assert answers[0][0] == "not_found"


async def test_mcp_tool_is_the_plain_not_found(tool_app: Bast) -> None:
    member = await make_member("owner@shop.io")
    other = await make_member("other@shop.io")
    _, theirs = await make_order(other)
    async with mcp_client(tool_app, member.headers) as session:
        foreign = error(await session.call_tool("tool_peek_order", {"order_id": uid(theirs)}))
        unknown = error(await session.call_tool("tool_peek_order", {"order_id": str(uuid4())}))
    assert foreign == unknown
    assert foreign["code"] == "not_found"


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


async def test_a_graphql_subscription_is_the_plain_not_found(realtime: TestClient) -> None:
    _, buyer, _ = await team(realtime, "First")
    stranger, _, _ = await team(realtime, "Second")
    theirs = await _place(realtime, buyer)
    query = "subscription($id: ID!) { orderDeleted(id: $id) }"
    answers = []
    for named in (theirs, str(uuid4())):
        async with graphql(realtime, stranger) as socket:
            id = await socket.subscribe(query, id=named)
            refused = await socket.frame()
            assert refused["type"] == "next" and refused["payload"]["data"] is None, refused
            (failure,) = refused["payload"]["errors"]
            answers.append((failure["extensions"]["code"], failure["message"]))
            assert await socket.frame() == {"id": id, "type": "complete"}
    assert answers[0] == answers[1]
    assert answers[0][0] == "not_found"
