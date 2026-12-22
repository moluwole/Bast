"""`TestClient.call(..., via="graphql")` and `TestClient.graphql` (tests/apps/testing_app.py): the
data is REST's, errors are 200 with their code, a delete gives None."""

from typing import Any

import pytest

from bast.testing import TestClient
from tests.testing.helpers import make


@pytest.mark.parametrize(
    ("action", "inputs"),
    [
        ("get_gizmo", lambda gizmo: {"gizmo_id": gizmo["id"]}),
        ("list_gizmos", lambda gizmo: {"first": 5, "name": gizmo["name"]}),
        ("rename_gizmo", lambda gizmo: {"gizmo_id": gizmo["id"], "name": "cog"}),
        ("update_gizmo", lambda gizmo: {"gizmo_id": gizmo["id"], "name": "cog"}),
        ("shout", lambda gizmo: {"text": "hi"}),
    ],
)
async def test_graphql_call_data_equals_rest_data(client: TestClient, action: str, inputs: Any) -> None:
    gizmo = await make(client)
    await make(client, "other")
    through_graphql = await client.call(action, inputs(gizmo), via="graphql")
    assert (through_graphql.via, through_graphql.status, through_graphql.error) == ("graphql", 200, None)
    assert through_graphql.raw is not None and through_graphql.raw.request.url.path == "/graphql"
    data = through_graphql.ok()
    # The same call again over REST: a mutation is idempotent here, but `updated_at` moves on.
    through_rest = (await client.call(action, inputs(gizmo))).ok()
    if action in ("rename_gizmo", "update_gizmo"):
        assert data["updated_at"] <= through_rest["updated_at"]
        data["updated_at"] = through_rest["updated_at"]
    assert data == through_rest


async def test_graphql_error_is_200_with_code(client: TestClient) -> None:
    missing = await client.call("get_gizmo", {"gizmo_id": 999}, via="graphql")
    assert (missing.via, missing.data, missing.error, missing.status) == ("graphql", None, "not_found", 200)
    assert missing.failed_with("not_found") and missing.message
    assert missing.raw is not None and missing.raw.status_code == 200


async def test_graphql_validation_error_has_rest_details(client: TestClient) -> None:
    through_graphql = await client.call("create_gizmo", {"name": "x" * 41}, via="graphql")
    through_rest = await client.call("create_gizmo", {"name": "x" * 41})
    assert (through_graphql.error, through_graphql.status) == ("validation_error", 200)
    assert through_graphql.details == through_rest.details
    assert isinstance(through_graphql.details, dict) and list(through_graphql.details) == ["name"]


async def test_graphql_delete_gives_none(client: TestClient) -> None:
    gizmo = await make(client)
    deleted = await client.call("delete_gizmo", {"gizmo_id": gizmo["id"]}, via="graphql")
    assert (deleted.data, deleted.error, deleted.status) == (None, None, 200)
    assert deleted.raw is not None and deleted.raw.json() == {"data": {"deleteGizmo": True}}
    assert (await client.call("get_gizmo", {"gizmo_id": gizmo["id"]})).failed_with("not_found")


async def test_select_replaces_the_selection_and_keys_are_snake_cased(client: TestClient) -> None:
    gizmo = await make(client)
    picked = await client.call("get_gizmo", {"gizmo_id": gizmo["id"]}, via="graphql", select="id createdAt")
    assert picked.ok() == {"id": gizmo["id"], "created_at": gizmo["created_at"]}
    aliased = await client.call("get_gizmo", {"gizmo_id": gizmo["id"]}, via="graphql", select="id madeAt: createdAt")
    assert aliased.ok() == {"id": gizmo["id"], "made_at": gizmo["created_at"]}


async def test_json_results_are_not_renamed(client: TestClient) -> None:
    """A JSON scalar is the action's own value, as REST sends it: its keys are left alone."""
    shouted = await client.call("shout", {"text": "hi"}, via="graphql")
    assert shouted.ok() == {"text": "HI"}


async def test_client_graphql_returns_the_raw_body(client: TestClient) -> None:
    gizmo = await make(client)
    body = await client.graphql("query($id: Int!) { gizmo(id: $id) { name createdAt } }", {"id": gizmo["id"]})
    assert body == {"data": {"gizmo": {"name": "sprocket", "createdAt": gizmo["created_at"]}}}
    assert await client.graphql("{ shout(text: \"a\") }") == {"data": {"shout": {"text": "A"}}}
    refused = await client.graphql("{ nope }")
    assert refused["errors"][0]["extensions"]["code"] == "bad_request"


async def test_graphql_door_refusal_is_a_request_error(client: TestClient) -> None:
    """A document GraphQL refuses (a scalar given a selection) is an error `Result`, not an exception."""
    result = await client.call("shout", {"text": "hi"}, via="graphql", select="text")
    assert (result.error, result.status) == ("bad_request", 200)


async def test_graphql_error_without_a_code_raises(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """An error entry without Bast's `extensions.code` is not a Bast answer: an AssertionError showing it."""
    from bast import graphql as bast_graphql

    monkeypatch.setattr(bast_graphql, "_format_error", lambda error: {"message": error.message})
    with pytest.raises(AssertionError, match=r"extensions\.code.*'message'"):
        await client.call("get_gizmo", {"gizmo_id": 999}, via="graphql")
