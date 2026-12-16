"""Typed outputs over the MCP door: a tool declared to return an object class (a Pydantic model, a
dataclass, a TypedDict) lists an output schema and answers structured content, both of the declared shape,
the same JSON REST answers; a value that does not match the declared type is refused."""

import sys
from collections.abc import AsyncIterator
from typing import Any

import orjson
import pytest
from mcp.types import TextContent, Tool
from starlette.datastructures import Headers

from bast import Bast, Settings
from bast.database import engine as bast_db
from bast.mcp.door import call_tool
from tests.support.mcp import error, http, mcp_client, running

APP = "tests.apps.typedtools"
NO_HEADERS = Headers({})


@pytest.fixture
async def typed(settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    sys.modules.pop(APP, None)
    app = Bast(modules=[APP], features=("database", "mcp"), settings=settings)
    try:
        yield app
    finally:
        await app.database.engine.dispose()
        bast_db.reset()


async def listed(app: Bast) -> dict[str, Tool]:
    async with running(app), mcp_client(app) as client:
        return {tool.name: tool for tool in (await client.list_tools()).tools}


async def test_tools_list_has_output_schema(typed: Bast) -> None:
    tools = await listed(typed)
    schema = tools["create_depot"].output_schema
    assert schema is not None
    assert schema["type"] == "object"  # MCP requires an object at the root
    assert set(schema["properties"]) == {"depot", "errors"}
    assert "DepotError" in orjson.dumps(schema).decode()


async def test_a_self_referencing_root_has_an_object_output_schema(typed: Bast) -> None:
    tools = await listed(typed)
    schema = tools["grow_branch"].output_schema
    assert schema is not None
    assert schema["type"] == "object" and "$ref" not in schema
    assert set(schema["properties"]) == {"label", "children"}
    assert "Branch" in schema["$defs"]  # kept: the nested references point into it
    async with running(typed), mcp_client(typed) as client:
        result = await client.call_tool("grow_branch", {})  # the SDK client checks the content against the schema
    assert result.is_error is not True
    assert result.structured_content == {"label": "root", "children": [{"label": "leaf", "children": []}]}


async def test_optional_list_and_leaf_roots_have_no_output_schema(typed: Bast) -> None:
    tools = await listed(typed)
    for name in ("maybe_summary", "many_summaries", "plain_text"):
        assert tools[name].output_schema is None, name


async def test_tool_call_structured_content_matches_text_and_rest(typed: Bast) -> None:
    async with running(typed):
        async with mcp_client(typed) as client:
            result = await client.call_tool("create_depot", {})
        async with http(typed) as rest:
            over_rest = await rest.post("/api/create-depot", json={})
    assert result.is_error is not True
    [item] = result.content
    assert isinstance(item, TextContent)
    assert result.structured_content is not None
    assert result.structured_content == orjson.loads(item.text)
    assert over_rest.status_code == 200, over_rest.text
    assert result.structured_content == over_rest.json()
    assert result.structured_content["depot"]["name"] == "North"
    assert result.structured_content["errors"] == [{"field": "name", "message": "taken"}]


async def test_hidden_field_absent_in_structured_content(typed: Bast) -> None:
    tools = await listed(typed)
    async with running(typed):
        result = await call_tool("create_depot", {}, NO_HEADERS, typed.settings)
    [item] = result.content
    assert isinstance(item, TextContent)
    assert "secret_code" not in item.text and "s3cr3t-code" not in item.text
    assert result.structured_content is not None
    assert "secret_code" not in orjson.dumps(result.structured_content).decode()
    assert "s3cr3t-code" not in orjson.dumps(result.structured_content).decode()
    assert "secret_code" not in orjson.dumps(tools["create_depot"].output_schema).decode()


async def test_leaf_tool_has_no_structured_content(typed: Bast) -> None:
    async with running(typed):
        result = await call_tool("plain_text", {}, NO_HEADERS, typed.settings)
    assert result.structured_content is None
    assert result.is_error is not True


async def test_dict_for_a_model_is_refused_and_leaks_nothing(typed: Bast, caplog: pytest.LogCaptureFixture) -> None:
    async with running(typed):
        result = await call_tool("summarize_wrongly", {}, NO_HEADERS, typed.settings)
    assert error(result)["code"] == "internal_error"
    assert result.structured_content is None
    text = orjson.dumps([c.model_dump() for c in result.content]).decode()
    assert "leaked_key" not in text and "inferred-value" not in text and "North" not in text
    assert "inferred-value" not in caplog.text


async def test_renderer_is_built_once_per_spec(typed: Bast) -> None:
    from bast.actions import registry
    from bast.serialization import renderer_of

    spec: Any = registry["create_depot"]
    assert renderer_of(spec) is renderer_of(spec)


async def test_typeddict_root_schema_and_structured_content_match_rest(typed: Bast) -> None:
    tools = await listed(typed)
    schema = tools["keys_root"].output_schema
    assert schema is not None
    assert schema["type"] == "object" and schema["required"] == ["name"]
    assert set(schema["properties"]) == {"name", "nickname"}
    async with running(typed):
        result = await call_tool("keys_root", {}, NO_HEADERS, typed.settings)
        async with http(typed) as rest:
            over_rest = await rest.post("/api/keys-root", json={})
    assert result.structured_content == {"name": "North"}  # undeclared key dropped, missing NotRequired key omitted
    assert over_rest.status_code == 200 and over_rest.json() == result.structured_content
    [item] = result.content
    assert isinstance(item, TextContent) and "leaked_key" not in item.text and "inferred-value" not in item.text
