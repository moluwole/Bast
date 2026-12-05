"""`TestClient.call` through REST, the MCP tool door and `run_action` (internal); `tool()`, `tools()`
and `doors_for` (tests/apps/testing_app.py).

The GraphQL door is Task 5's: the cross-door test below lists the doors it covers in `CROSS_DOORS`.
"""

import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Bast, Settings
from bast.database import engine as bast_db
from bast.models import registry
from bast.testing import Result, TestClient, Via
from bast.testing.doors import doors_for

APP_MODULE = "tests.apps.testing_app"
CROSS_DOORS: tuple[Via, ...] = ("rest", "tool", "internal")
"""The doors the cross-door tests run through (Task 5 adds "graphql")."""


@pytest.fixture
async def app(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    sys.modules.pop(APP_MODULE, None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/testing_app.db"
    built = Bast(modules=[APP_MODULE], features=("database", "mcp"), settings=settings.model_copy(update={"database_url": url}))
    engine = built.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield built
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[TestClient]:
    async with TestClient(app) as c:
        yield c


async def make(client: TestClient, name: str = "sprocket") -> dict[str, Any]:
    created: dict[str, Any] = (await client.call("create_gizmo", {"name": name})).ok()
    return created


# --- REST ------------------------------------------------------------------------------------------


async def test_rest_create_then_get_round_trips(client: TestClient) -> None:
    created = await client.call("create_gizmo", {"name": "sprocket"})
    assert isinstance(created, Result)
    assert (created.via, created.status, created.error) == ("rest", 201, None)
    assert created.raw is not None and created.raw.request.url.path == "/api/gizmos"
    gizmo = created.ok()
    assert gizmo["name"] == "sprocket" and isinstance(gizmo["id"], int)

    fetched = await client.call("get_gizmo", {"gizmo_id": gizmo["id"]})
    assert fetched.status == 200
    assert fetched.raw is not None and fetched.raw.request.url.path == f"/api/gizmos/{gizmo['id']}"
    assert fetched.ok() == gizmo

    renamed = await client.call("rename_gizmo", {"gizmo_id": gizmo["id"], "name": "cog"})
    assert renamed.ok() == {**gizmo, "name": "cog", "updated_at": renamed.ok()["updated_at"]}


async def test_rest_validation_error_is_422_result(client: TestClient) -> None:
    result = await client.call("create_gizmo", {"name": "x" * 41})
    assert (result.error, result.status) == ("validation_error", 422)
    assert result.failed_with("validation_error")
    assert isinstance(result.details, list) and result.details[0]["loc"] == ["name"]
    assert result.message


async def test_rest_delete_gives_none_data_and_204(client: TestClient) -> None:
    gizmo = await make(client)
    deleted = await client.call("delete_gizmo", {"gizmo_id": gizmo["id"]})
    assert (deleted.data, deleted.error, deleted.status) == (None, None, 204)
    assert deleted.raw is not None and deleted.raw.request.method == "DELETE"
    assert (await client.call("get_gizmo", {"gizmo_id": gizmo["id"]})).failed_with("not_found")


async def test_rest_get_sends_the_rest_as_query_parameters(client: TestClient) -> None:
    await make(client, "a")
    await make(client, "b")
    listed = await client.call("list_gizmos", {"name": "b", "first": 5})
    assert listed.raw is not None and dict(listed.raw.request.url.params) == {"name": "b", "first": "5"}
    assert [item["name"] for item in listed.ok()["items"]] == ["b"]


# --- the tool door ---------------------------------------------------------------------------------


async def test_tool_call_returns_same_data_as_rest(client: TestClient) -> None:
    gizmo = await make(client)
    through_tool = await client.call("get_gizmo", {"gizmo_id": gizmo["id"]}, via="tool")
    assert (through_tool.via, through_tool.status, through_tool.error) == ("tool", 200, None)
    assert through_tool.raw is not None and through_tool.raw.request.url.path == "/mcp"
    assert through_tool.ok() == gizmo
    assert (await client.tool("get_gizmo", {"gizmo_id": gizmo["id"]})).ok() == gizmo


async def test_tool_error_is_result_with_rest_status(client: TestClient) -> None:
    result = await client.call("get_gizmo", {"gizmo_id": 999}, via="tool")
    assert (result.via, result.error, result.status) == ("tool", "not_found", 404)
    assert result.failed_with("not_found")
    assert result.message


async def test_tool_validation_error_carries_details(client: TestClient) -> None:
    result = await client.tool("rename_gizmo", {"gizmo_id": 1})
    assert (result.error, result.status) == ("validation_error", 422)
    assert isinstance(result.details, list) and result.details[0]["loc"] == ["name"]


async def test_tool_delete_gives_none_data_and_200(client: TestClient) -> None:
    gizmo = await make(client)
    deleted = await client.call("delete_gizmo", {"gizmo_id": gizmo["id"]}, via="tool")
    assert (deleted.data, deleted.error, deleted.status) == (None, None, 200)


async def test_jsonrpc_error_in_the_envelope_raises(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.testing import doors

    monkeypatch.setattr(doors, "JSONRPC_VERSION", "1.0")  # the door refuses the envelope itself
    with pytest.raises(AssertionError, match="-32600"):
        await client.tool("get_gizmo", {"gizmo_id": 1})


async def test_tools_lists_the_marked_actions(client: TestClient) -> None:
    names = {tool["name"] for tool in await client.tools()}
    assert {"list_gizmos", "get_gizmo", "delete_gizmo", "rename_gizmo"} <= names
    assert not names & {"create_gizmo", "update_gizmo", "shout", "count_gizmos"}
    [rename] = [tool for tool in await client.tools() if tool["name"] == "rename_gizmo"]
    assert "inputSchema" in rename


# --- internal --------------------------------------------------------------------------------------


async def test_internal_reaches_internal_only_action(client: TestClient) -> None:
    await make(client)
    result = await client.call("count_gizmos", via="internal")
    assert (result.via, result.status, result.raw) == ("internal", 200, None)
    assert result.ok() == {"count": 1, "actor": "system"}


async def test_internal_returns_the_same_data_as_rest(client: TestClient) -> None:
    gizmo = await make(client)
    assert (await client.call("get_gizmo", {"gizmo_id": gizmo["id"]}, via="internal")).ok() == gizmo
    created = (await client.call("create_gizmo", {"name": "widget"}, via="internal")).ok()
    assert created == (await client.call("get_gizmo", {"gizmo_id": created["id"]})).ok()
    deleted = await client.call("delete_gizmo", {"gizmo_id": created["id"]}, via="internal")
    assert (deleted.data, deleted.error, deleted.status) == (None, None, 200)


async def test_internal_error_is_result(client: TestClient) -> None:
    missing = await client.call("get_gizmo", {"gizmo_id": 999}, via="internal")
    assert (missing.via, missing.error, missing.status, missing.raw) == ("internal", "not_found", 404, None)
    assert missing.failed_with("not_found") and missing.message

    invalid = await client.call("create_gizmo", {"name": "x" * 41}, via="internal")
    assert (invalid.error, invalid.status) == ("validation_error", 422)
    assert isinstance(invalid.details, list) and invalid.details[0]["loc"] == ["name"]


# --- every door ------------------------------------------------------------------------------------


@pytest.mark.parametrize("via", CROSS_DOORS)
async def test_list_result_has_items_and_next_cursor_via_each_door(client: TestClient, via: Via) -> None:
    for name in ("a", "b", "c"):
        await make(client, name)
    first = (await client.call("list_gizmos", {"first": 2}, via=via)).ok()
    assert set(first) == {"items", "next_cursor"}
    assert [item["name"] for item in first["items"]] == ["a", "b"]
    assert isinstance(first["next_cursor"], str)
    rest = (await client.call("list_gizmos", {"first": 2, "after": first["next_cursor"]}, via=via)).ok()
    assert [item["name"] for item in rest["items"]] == ["c"] and rest["next_cursor"] is None
    assert first == (await client.call("list_gizmos", {"first": 2})).ok()


# --- lookups ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("via", ["rest", "graphql", "tool", "internal"])
async def test_unknown_action_raises_lookup_error(client: TestClient, via: Via) -> None:
    with pytest.raises(LookupError, match=r"^No action named 'make_tea' in this app$"):
        await client.call("make_tea", via=via)


async def test_tool_via_for_unmarked_action_raises_lookup_error(client: TestClient) -> None:
    with pytest.raises(LookupError, match=r"tool door.*'create_gizmo'.*not a tool"):
        await client.call("create_gizmo", {"name": "x"}, via="tool")
    with pytest.raises(LookupError, match=r"tool door.*'shout'.*not a tool"):
        await client.call("shout", {"text": "hi"}, via="tool")


async def test_tool_sends_any_name_and_gives_the_door_answer(client: TestClient) -> None:
    """`tool()` is the raw door: no lookup, so a test can see what the door says to a name it does not serve."""
    unmarked = await client.tool("shout", {"text": "hi"})
    assert (unmarked.error, unmarked.status, unmarked.message) == ("not_found", 404, "Unknown tool")


@pytest.mark.parametrize("via", ["rest", "graphql", "tool"])
async def test_door_for_internal_only_action_raises_lookup_error(client: TestClient, via: Via) -> None:
    with pytest.raises(LookupError, match=rf"{via} door.*'count_gizmos'.*internal-only"):
        await client.call("count_gizmos", via=via)


async def test_tool_door_of_an_app_without_mcp_raises_lookup_error(settings: Settings, fresh_process: None) -> None:
    app = Bast(modules=["tests.apps.bare"], features=[], settings=settings.model_copy(update={"database_url": None}))
    sys.modules.pop("tests.apps.toolbox", None)
    async with TestClient(app) as c:
        with pytest.raises(LookupError, match=r"tool door.*'mcp' feature"):
            await c.tool("echo", {"text": "x"})
        with pytest.raises(LookupError, match=r"tool door.*'mcp' feature"):
            await c.tools()


async def test_select_is_for_the_graphql_door_only(client: TestClient) -> None:
    with pytest.raises(ValueError, match="graphql"):
        await client.call("list_gizmos", via="rest", select="items { id }")


def test_doors_for_lists_only_serving_doors(app: Bast) -> None:
    assert doors_for(app, "get_gizmo") == ("rest", "graphql", "tool", "internal")
    assert doors_for(app, "create_gizmo") == ("rest", "graphql", "internal")
    assert doors_for(app, "shout") == ("rest", "graphql", "internal")
    assert doors_for(app, "count_gizmos") == ("internal",)
    with pytest.raises(LookupError, match=r"^No action named 'make_tea' in this app$"):
        doors_for(app, "make_tea")


def test_doors_for_is_exported_from_bast_testing() -> None:
    import bast.testing
    from bast.testing import doors

    assert bast.testing.doors_for is doors.doors_for
    assert "doors_for" in bast.testing.__all__
