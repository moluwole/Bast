import pytest

from bast.graphql import root_field
from bast.testing import ALL_DOORS, TestClient, Via, doors_for


# --8<-- [start:every-door]
@pytest.mark.parametrize("via", ALL_DOORS)
async def test_write_a_memo_through_every_door(client: TestClient, via: Via) -> None:
    ada = client.as_user(await client.users.create(email="ada@example.com", org="Acme"))

    memo = (await ada.call("write_memo", {"text": "Order paper"}, via=via)).ok()

    assert memo["text"] == "Order paper"
    assert memo["approved"] is False
# --8<-- [end:every-door]


# --8<-- [start:same-data]
async def test_every_door_gives_the_same_data(client: TestClient) -> None:
    ada = client.as_user(await client.users.create(email="ada@example.com", org="Acme"))
    memo = (await ada.call("write_memo", {"text": "Order paper"})).ok()

    answers = [(await ada.call("get_memo", {"memo_id": memo["id"]}, via=via)).ok() for via in ALL_DOORS]

    assert all(answer == answers[0] for answer in answers)
# --8<-- [end:same-data]


# --8<-- [start:doors-for]
async def test_which_doors_serve_an_action(client: TestClient) -> None:
    assert doors_for(client.app, "write_memo") == ("rest", "graphql", "tool", "websocket", "internal")
# --8<-- [end:doors-for]


# --8<-- [start:errors]
async def test_a_refusal_is_the_same_everywhere(client: TestClient) -> None:
    ada = client.as_user(await client.users.create(email="ada@example.com", org="Acme", role="member"))
    memo = (await ada.call("write_memo", {"text": "Order paper"})).ok()

    for via in ALL_DOORS:
        refused = await ada.call("approve_memo", {"memo_id": memo["id"]}, via=via)
        assert refused.failed_with("forbidden")  # REST answers 403, GraphQL answers 200 with an error
        refused.assert_error("forbidden")
# --8<-- [end:errors]


# --8<-- [start:status]
async def test_what_each_door_really_says(client: TestClient) -> None:
    ada = client.as_user(await client.users.create(email="ada@example.com", org="Acme"))

    over_rest = await ada.call("get_memo", {"memo_id": 999}, via="rest")
    over_graphql = await ada.call("get_memo", {"memo_id": 999}, via="graphql")

    assert over_rest.failed_with("not_found") and over_rest.status == 404
    assert over_graphql.failed_with("not_found") and over_graphql.status == 200  # GraphQL always answers 200
# --8<-- [end:status]


# --8<-- [start:select]
async def test_a_graphql_selection_of_your_own(client: TestClient) -> None:
    ada = client.as_user(await client.users.create(email="ada@example.com", org="Acme"))
    memo = (await ada.call("write_memo", {"text": "Order paper"})).ok()

    only_text = await ada.call("get_memo", {"memo_id": memo["id"]}, via="graphql", select="text")

    assert only_text.ok() == {"text": "Order paper"}
# --8<-- [end:select]


# --8<-- [start:graphql-raw]
async def test_a_graphql_document_of_your_own(client: TestClient) -> None:
    ada = client.as_user(await client.users.create(email="ada@example.com", org="Acme"))
    await ada.call("write_memo", {"text": "Order paper"})

    body = await ada.graphql("query($id: Int!) { memo(id: $id) { text approved } }", {"id": 1})

    assert body == {"data": {"memo": {"text": "Order paper", "approved": False}}}
# --8<-- [end:graphql-raw]


# --8<-- [start:tool]
async def test_the_tool_door_as_a_client_sees_it(client: TestClient) -> None:
    ada = client.as_user(await client.users.create(email="ada@example.com", org="Acme"))

    names = {tool["name"] for tool in await ada.tools()}
    assert {"write_memo", "approve_memo", "get_memo", "list_memos"} <= names

    memo = (await ada.tool("write_memo", {"text": "Order paper"})).ok()
    assert memo["text"] == "Order paper"
    assert (await ada.tool("no_such_tool", {})).error is not None  # the door's own answer: no lookup first
# --8<-- [end:tool]


# --8<-- [start:rest]
async def test_raw_http_onto_the_app(client: TestClient) -> None:
    ada = client.as_user(await client.users.create(email="ada@example.com", org="Acme"))

    response = await ada.rest.post("/api/memos", json={"text": "Order paper"})

    assert response.status_code == 200
    assert response.json()["text"] == "Order paper"
# --8<-- [end:rest]


# --8<-- [start:root-field]
async def test_where_an_action_sits_in_the_schema(client: TestClient) -> None:
    spec = next(spec for spec in client.app.specs if spec.name == "approve_memo")

    field = root_field(spec)

    assert (field.root, field.name) == ("mutation", "approveMemo")
    assert field.arguments == {"memo_id": "memoId"}  # input name to GraphQL argument name
# --8<-- [end:root-field]
