"""Helpers for tests that drive the MCP door: run an app's lifespan, talk to it with the SDK's client, read tool results."""

import sys
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import orjson
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, TextContent

from bast import Bast, Settings, policies
from bast.mcp import PATH
# The personal token actions (`create_mcp_token`, ...) and their model, registered once, at import, outside any
# test's registry snapshot. Imported first by an app built inside a test, they were registered in its snapshot
# and forgotten after it, while the module stayed imported: every later app with `mcp` had no token actions
# (`POST /api/auth/mcp-tokens` answered 404). Every test that drives the MCP door imports this module.
from bast.mcp import actions as _token_actions  # noqa: F401  # pyright: ignore[reportUnusedImport]
from bast.testing.lifespan import running as running  # re-exported: the MCP tests import it from here

TOOLBOX = "tests.apps.toolbox"
URL = f"http://test{PATH}"


@asynccontextmanager
async def http(app: Bast, headers: Mapping[str, str] | None = None) -> AsyncGenerator[httpx2.AsyncClient]:
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test") as client:
        client.headers.update(dict(headers or {}))
        yield client


@asynccontextmanager
async def mcp_client(app: Bast, headers: Mapping[str, str] | None = None) -> AsyncGenerator[Client]:
    """The SDK's own client, talking to `app`'s door over HTTP in process (the app must be running)."""
    async with http(app, headers) as transport:
        async with Client(streamable_http_client(URL, http_client=transport)) as client:
            yield client


def body(result: CallToolResult) -> Any:
    """The JSON in the single text item of a tool result."""
    [item] = result.content
    assert isinstance(item, TextContent)
    return orjson.loads(item.text)


def error(result: CallToolResult) -> dict[str, Any]:
    assert result.is_error is True
    error_body: dict[str, Any] = body(result)["error"]
    return error_body


def build_toolbox(
    settings: Settings, action_middleware: Sequence[object] | None = None, doors: Sequence[str] | None = None
) -> Bast:
    """The toolbox app, its module imported afresh (inside the test's registry snapshots); `doors` as `Bast(doors=...)`."""
    sys.modules.pop(TOOLBOX, None)
    # Registered for good when another test module imported the toolbox at collection; the policy
    # snapshot restores it after the test.
    policies._policies.pop("toolbox.refused", None)  # pyright: ignore[reportPrivateUsage]
    kernel = settings.model_copy(update={"database_url": None, "app_key": None})
    return Bast(modules=[TOOLBOX], features=("mcp",), settings=kernel, action_middleware=action_middleware, doors=doors)
