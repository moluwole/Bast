"""A page of a result class on every door (17tnw2bwetg): the same data on REST, GraphQL, the MCP tool door, the WebSocket,
from code and in a page template, and a wrong row refused with the write rolled back (tests/apps/typed_page_doors.py)."""

import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Settings
from bast._context import context, system
from bast.actions import registry
from bast.pipeline import run_action
from bast.serialization import ResultMismatch, template_renderer_of
from bast.testing import ALL_DOORS, TestClient, Via
from tests.support.mcp import mcp_client
from tests.testing.conftest import built_app

EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)
SYSTEM = system("test")


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app("tests.apps.typed_page_doors", ("database", "mcp", "realtime"), tmp_path, settings) as built:
        async with TestClient(built) as c:
            yield c


async def _players(*names: str) -> list[int]:
    from tests.apps.typed_page_doors import Player

    async with context(actor=SYSTEM, org=None):
        made = [Player(name=name) for name in names]
        for player in made:
            await player.save()
        return [player.id for player in made]


async def _count() -> int:
    from tests.apps.typed_page_doors import Player

    async with context(actor=SYSTEM, org=None):
        return await Player.query().count()


def _numbered(items: list[Any], page: int, more: bool) -> dict[str, Any]:
    return {"items": items, "total_count": 3, "page": page, "page_size": 2, "has_next_page": more}


@EVERY_DOOR
@pytest.mark.parametrize("name", ["rows", "datas", "keys"])
async def test_a_numbered_page_of_rows(client: TestClient, via: Via, name: str) -> None:
    ada, bob, cy = await _players("ada", "bob", "cy")
    first = (await client.call(name, {}, via=via)).ok()
    assert first == _numbered([{"player_id": ada, "label": "ADA"}, {"player_id": bob, "label": "BOB"}], 1, True)
    assert (await client.call(name, {"page": 2}, via=via)).ok() == _numbered([{"player_id": cy, "label": "CY"}], 2, False)
    assert (await client.call(name, {"page": 9}, via=via)).ok() == _numbered([], 9, False)


@EVERY_DOOR
async def test_a_cursor_page_of_rows(client: TestClient, via: Via) -> None:
    assert (await client.call("rows_by_cursor", {}, via=via)).ok() == {"items": [], "next_cursor": None}
    ids = await _players("ada", "bob", "cy")
    first = (await client.call("rows_by_cursor", {}, via=via)).ok()
    assert [row["player_id"] for row in first["items"]] == ids[:2] and first["next_cursor"]
    last = (await client.call("rows_by_cursor", {"after": first["next_cursor"]}, via=via)).ok()
    assert last == {"items": [{"player_id": ids[2], "label": "CY"}], "next_cursor": None}


@EVERY_DOOR
@pytest.mark.parametrize(
    ("name", "refusal"),
    [
        ("sign_wrongly", r"expected PlayerRow, got Player at items\[0\]"),
        ("count_wrongly", "expected int, got str at total_count"),
        ("page_wrongly", "expected Page, got OffsetPage"),
    ],
)
async def test_a_wrong_page_is_an_internal_error_and_rolls_back(
    client: TestClient, via: Via, name: str, refusal: str
) -> None:
    if via == "internal":  # a call from code raises the mismatch itself
        with pytest.raises(ResultMismatch, match=refusal):
            await client.call(name, {}, via=via)
    else:
        result = await client.call(name, {}, via=via)
        assert result.failed_with("internal_error")
        assert "never-kept" not in str(result)
    assert await _count() == 0


async def test_a_page_template_gets_the_rows_and_a_wrong_one_rolls_back(client: TestClient) -> None:
    [ada] = await _players("ada")

    async def shown(name: str) -> Any:
        spec = registry[name]
        return await run_action(
            spec, {}, actor=SYSTEM, organization_id=None, via="internal", render=template_renderer_of(spec)
        )

    assert await shown("rows") == {
        "items": [{"player_id": ada, "label": "ADA"}], "total_count": 1, "page": 1, "page_size": 2, "has_next_page": False,
    }
    with pytest.raises(ResultMismatch):
        await shown("sign_wrongly")
    assert await _count() == 1


async def test_the_chosen_name_is_in_the_served_schema(client: TestClient) -> None:
    schema = client.app.graphql_schema.as_str()
    assert "): Roster\n" in schema and "type PlayerRowPage {" in schema and "type PlayerDataOffsetPage {" in schema


# --- the MCP definitions ----------------------------------------------------------------------------


async def test_a_tool_returning_a_page_of_rows_declares_its_schema(client: TestClient) -> None:
    ids = await _players("ada")
    async with mcp_client(client.app) as mcp:
        tools = {tool.name: tool for tool in (await mcp.list_tools()).tools}
        for name, keys in (
            ("rows", ["items", "total_count", "page", "page_size", "has_next_page"]),
            ("datas", ["items", "total_count", "page", "page_size", "has_next_page"]),
            ("keys", ["items", "total_count", "page", "page_size", "has_next_page"]),
            ("rows_by_cursor", ["items", "next_cursor"]),
        ):
            schema = tools[name].output_schema
            assert schema is not None and schema["type"] == "object" and "$ref" not in schema
            assert list(schema["properties"]) == keys == schema["required"]
            assert "Query" not in schema["description"]  # for the client, not the Python class's docstring
            result = await mcp.call_tool(name, {})  # the SDK client checks the content against the schema
            assert result.is_error is not True
            assert result.structured_content is not None
            assert result.structured_content["items"] == [{"player_id": ids[0], "label": "ADA"}]


async def test_rows_that_hold_a_record_fit_their_schema(client: TestClient) -> None:
    [ada] = await _players("ada")
    async with mcp_client(client.app) as mcp:
        tools = {tool.name: tool for tool in (await mcp.list_tools()).tools}
        assert tools["holdings"].output_schema is not None
        content = (await mcp.call_tool("holdings", {})).structured_content
    assert content is not None
    [row] = content["items"]
    assert row["player"]["id"] == ada and row["others"] == [row["player"]] and row["score"] == str(2**60)


async def test_other_pages_declare_no_schema_and_send_no_structured_content(client: TestClient) -> None:
    async with mcp_client(client.app) as mcp:
        tools = {tool.name: tool for tool in (await mcp.list_tools()).tools}
        for name in ("maybe_rows", "opaques", "records"):
            assert tools[name].output_schema is None, name
            result = await mcp.call_tool(name, {})
            assert result.is_error is not True and result.structured_content is None, name


async def test_a_row_class_with_no_json_schema_is_logged_once_at_start(
    tmp_path: Path, settings: Settings, fresh_process: None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="bast.mcp"):
        async with built_app("tests.apps.typed_page_doors", ("database", "mcp", "realtime"), tmp_path, settings) as built:
            async with TestClient(built) as c:
                for _ in range(2):
                    assert (await c.call("opaques", {}, via="tool")).ok()["items"] == [{"player_id": 1, "opaque": None}]
    [message] = [record.getMessage() for record in caplog.records if record.name == "bast.mcp"]
    assert "'opaques'" in message and "OpaqueRow" in message and "output schema" in message
