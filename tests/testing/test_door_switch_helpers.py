"""The test helpers follow `Bast(doors=...)`: the default door is the first action door the app serves."""

from collections.abc import AsyncIterator, Sequence

import pytest

from bast import Bast, Settings
from bast.testing import TestClient
from bast.testing.doors import door_refusal, doors_for, find_spec, rest_routes

BARE = "tests.apps.bare"
QUOTE = {"symbol": "BAST", "quantity": 3}


def _bare(doors: Sequence[str]) -> Bast:
    return Bast(modules=[BARE], features=[], settings=Settings(), doors=doors)


@pytest.fixture
async def graphql_only(fresh_process: None) -> AsyncIterator[TestClient]:
    async with TestClient(_bare(["graphql"])) as client:
        yield client


async def test_default_door_is_graphql_when_rest_is_off(graphql_only: TestClient) -> None:
    result = await graphql_only.call("quote", QUOTE)
    assert result.via == "graphql"
    assert result.data == {"symbol": "BAST", "total": "7.50"}


async def test_rest_call_is_refused_when_rest_is_off(graphql_only: TestClient) -> None:
    with pytest.raises(LookupError, match="turns the REST door off"):
        await graphql_only.call("quote", QUOTE, via="rest")


def test_doors_for_leaves_out_the_door_turned_off(fresh_process: None) -> None:
    assert doors_for(_bare(["graphql"]), "quote") == ("graphql", "internal")


def test_rest_routes_empty_when_rest_is_off(fresh_process: None) -> None:
    assert rest_routes(_bare(["graphql"])) == {}


def test_refusal_messages(fresh_process: None) -> None:
    app = _bare(["graphql"])
    spec = find_spec(app, "quote")
    assert door_refusal(app, spec, "rest") == (
        "The rest door does not serve 'quote': this app turns the REST door off (doors=('graphql',))"
    )
    off = _bare(["rest"])
    assert door_refusal(off, find_spec(off, "quote"), "graphql") == (
        "The graphql door does not serve 'quote': this app turns the GraphQL door off (doors=('rest',))"
    )


async def test_no_action_door_needs_via(fresh_process: None) -> None:
    async with TestClient(_bare([])) as client:
        with pytest.raises(LookupError, match="serves neither the REST nor the GraphQL door.*via="):
            await client.call("quote", QUOTE)


async def test_default_stays_rest(fresh_process: None) -> None:
    async with TestClient(_bare(["rest", "graphql"])) as client:
        assert (await client.call("quote", QUOTE)).via == "rest"


@pytest.fixture
async def rest_only(fresh_process: None) -> AsyncIterator[TestClient]:
    async with TestClient(_bare(["rest"])) as client:
        yield client


async def test_default_door_is_rest_when_only_rest_is_on(rest_only: TestClient) -> None:
    assert (await rest_only.call("quote", QUOTE)).via == "rest"


def test_doors_for_leaves_out_graphql_turned_off(fresh_process: None) -> None:
    assert doors_for(_bare(["rest"]), "quote") == ("rest", "internal")


OFF = r"this app turns the GraphQL door off \(doors=\('rest',\)\)"


async def test_graphql_is_refused_when_graphql_is_off(rest_only: TestClient) -> None:
    with pytest.raises(LookupError, match=OFF):
        await rest_only.graphql('query { quote(symbol: "BAST", quantity: 3) }')


async def test_graphql_socket_is_refused_when_graphql_is_off(rest_only: TestClient) -> None:
    with pytest.raises(LookupError, match=OFF):
        async with rest_only.graphql_socket():
            pass


async def test_subscribe_is_refused_when_graphql_is_off(rest_only: TestClient) -> None:
    with pytest.raises(LookupError, match=OFF):
        async with rest_only.subscribe("subscription { orderCreated { id } }"):
            pass
