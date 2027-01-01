"""A page of a result class on every door (17tnw2bwetg): the same data on REST, GraphQL, the MCP tool door, the WebSocket,
from code and in a page template, and a wrong row refused with the write rolled back (tests/apps/typed_page_doors.py)."""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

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


async def test_a_page_template_is_not_given_an_undeclared_key(client: TestClient) -> None:
    spec = registry["wide_keys"]
    shown = await run_action(
        spec, {}, actor=SYSTEM, organization_id=None, via="internal", render=template_renderer_of(spec)
    )
    assert shown == {"items": [{"player_id": 1, "label": "ADA"}], "next_cursor": None}


@EVERY_DOOR
async def test_an_int_beyond_32_bits_fails_on_graphql_only(client: TestClient, via: Via) -> None:
    declared = (await client.call("big_declared_count", {}, via=via)).ok()
    assert int(declared["items"][0]["count"]) == 2**40
    count = await client.call("big_count", {}, via=via)
    total = await client.call("big_total", {}, via=via)
    if via == "graphql":
        assert count.failed_with("internal_error") and total.failed_with("internal_error")
    else:
        assert count.ok()["items"] == [{"count": 2**40}] and total.ok()["total_count"] == 2**40


async def test_the_chosen_name_is_in_the_served_schema(client: TestClient) -> None:
    schema = client.app.graphql_schema.as_str()
    assert "): Roster\n" in schema and "type PlayerRowPage {" in schema and "type PlayerDataOffsetPage {" in schema


async def test_a_tool_returning_a_page_declares_no_output_schema(client: TestClient) -> None:
    """Its answer is text, as before 17tnw2bwetg, until a schema always fits the answer (17tnw2bwg0u)."""
    [ada] = await _players("ada")
    async with mcp_client(client.app) as mcp:
        tools = {tool.name: tool for tool in (await mcp.list_tools()).tools}
        for name in ("rows", "datas", "keys", "rows_by_cursor", "maybe_rows", "records"):
            assert tools[name].output_schema is None, name
            result = await mcp.call_tool(name, {})
            assert result.is_error is not True and result.structured_content is None, name
        [text] = (await mcp.call_tool("rows", {})).content
    assert json.loads(cast(Any, text).text)["items"] == [{"player_id": ada, "label": "ADA"}]
