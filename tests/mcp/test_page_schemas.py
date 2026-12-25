"""The output schema of a tool returning a page of a result class (17tnw2bwetg): what the tool sends always fits it, or it
declares none. The SDK's client refuses an answer that does not fit (rows: tests/apps/tool_page_rows.py)."""

import dataclasses
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from bast import OffsetPage, Page, Settings
from bast.actions import registry
from bast.mcp.tools import tool_definitions
from bast.serialization import JsonRenderer
from bast.testing import TestClient
from tests.apps.tool_page_rows import SAID, UNSAID, Nested
from tests.support.mcp import mcp_client
from tests.testing.conftest import built_app


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app("tests.apps.tool_page_rows", ("database", "mcp"), tmp_path, settings) as built:
        async with TestClient(built) as c:
            yield c


def _schema(output_type: Any) -> dict[str, Any] | None:
    [tool] = tool_definitions([dataclasses.replace(registry["camel_members"], output_type=output_type)])
    return tool.output_schema


def _pages(cls: Any, row: Any) -> list[tuple[Any, Any]]:
    return [(Page[cls], Page([row], None)), (OffsetPage[cls], OffsetPage([row], 1, 1, 20, False))]


@pytest.mark.parametrize(("cls", "row"), SAID)
async def test_what_the_tool_sends_fits_its_schema(client: TestClient, cls: Any, row: Any) -> None:
    for output_type, page in _pages(cls, row):
        schema = _schema(output_type)
        assert schema is not None
        body = json.loads(JsonRenderer(output_type)(page))
        jsonschema.validate(body, schema)
        defined = schema["$defs"][cls.__name__]
        assert set(body["items"][0]) <= set(defined["properties"])  # each field by the name it is sent under


async def test_each_class_is_named_by_its_own_setting(client: TestClient) -> None:
    schema = _schema(Page[Nested])
    assert schema is not None
    names = {name: list(held["properties"]) for name, held in schema["$defs"].items()}
    assert names == {
        "Nested": ["row_id", "by_alias", "by_name", "after"],
        "CamelWritten": ["memberId", "firstName", "shoutedName"],
        "Camel": ["member_id"],
    }


@pytest.mark.parametrize(("cls", "row"), UNSAID)
async def test_a_serializer_that_does_not_say_what_it_returns_leaves_the_tool_without_a_schema(
    client: TestClient, caplog: pytest.LogCaptureFixture, cls: Any, row: Any
) -> None:
    for output_type, _ in _pages(cls, row):
        assert _schema(output_type) is None
    assert cls.__name__ in caplog.text and "output schema" in caplog.text


async def test_the_sdk_client_takes_the_answers(client: TestClient) -> None:
    async with mcp_client(client.app) as mcp:
        await mcp.list_tools()  # so the client checks each answer against its schema
        camel = await mcp.call_tool("camel_members", {})
        assert camel.structured_content == {"items": [{"member_id": 1}], "next_cursor": None}
        unsaid = await mcp.call_tool("unsaid_members", {})
        assert unsaid.is_error is not True and unsaid.structured_content is None
