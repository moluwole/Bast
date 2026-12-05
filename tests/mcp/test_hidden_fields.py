"""The MCP tool door and hidden fields: a `hidden=True` field is read-only by default, so a tool's
input schema has no property for it and sending it is a validation tool error that runs nothing;
`field(hidden=True, read_only=False)` is the write-only opt-in, listed and accepted."""

import sys
from collections.abc import AsyncIterator
from typing import Any

import pytest
from mcp.types import Tool
from starlette.datastructures import Headers

from bast import Bast, Settings
from bast.database import engine as bast_db
from bast.mcp.door import call_tool
from tests.support.mcp import body, error, mcp_client, running

APP = "tests.apps.vaulttools"
NO_HEADERS = Headers({})


@pytest.fixture
async def vault(settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    """The app with `database` (a model declares its input) and `mcp`; its actions never touch a table."""
    sys.modules.pop(APP, None)
    app = Bast(modules=[APP], features=("database", "mcp"), settings=settings)
    try:
        yield app
    finally:
        await app.database.engine.dispose()
        bast_db.reset()


def ran() -> list[str]:
    return sys.modules[APP].RAN


def properties(tool: Tool, parameter: str) -> dict[str, Any]:
    """The properties of the model input `parameter`, resolved through the schema's definitions."""
    schema = tool.input_schema
    ref = schema["properties"][parameter]["$ref"]
    properties: dict[str, Any] = schema["$defs"][ref.rsplit("/", 1)[1]]["properties"]
    return properties


async def listed(app: Bast) -> dict[str, Tool]:
    async with running(app), mcp_client(app) as client:
        return {tool.name: tool for tool in (await client.list_tools()).tools}


async def test_schema_omits_the_hidden_field_and_lists_the_write_only_one(vault: Bast) -> None:
    tools = await listed(vault)
    assert set(properties(tools["issue_keycard"], "card")) == {"label"}
    assert set(properties(tools["stash_locker"], "locker")) == {"label", "pin_code"}


async def test_hidden_field_is_a_validation_tool_error_and_runs_nothing(vault: Bast) -> None:
    async with running(vault):
        found = error(
            await call_tool("issue_keycard", {"card": {"label": "a", "digest": "secret-digest"}}, NO_HEADERS, vault.settings)
        )
    assert found["code"] == "validation_error"
    assert "secret-digest" not in str(found)
    assert [detail["loc"] for detail in found["details"]] == [["card", "digest"]]
    assert ran() == []


async def test_write_only_field_is_accepted(vault: Bast) -> None:
    async with running(vault), mcp_client(vault) as client:
        result = await client.call_tool("stash_locker", {"locker": {"label": "a", "pin_code": "1234"}})
        plain = await client.call_tool("issue_keycard", {"card": {"label": "a"}})
    assert result.is_error is False and body(result) == "stashed"
    assert plain.is_error is False and body(plain) == "issued"
    assert ran() == ["stash_locker", "issue_keycard"]
