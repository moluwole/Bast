"""Pins the parts of the official MCP SDK the tool door is built on (the `mcp` extra).

Each test asserts one thing the door relies on, against the installed SDK only (no Bast code): a
tiny low-level server behind the SDK's Streamable HTTP session manager, mounted in a Starlette app
and driven by the SDK's own client over `httpx2.ASGITransport` (no network). An SDK change that
breaks the door fails here first.
"""

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
)
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

PATH = "/mcp"
URL = f"http://test{PATH}"
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"n": {"type": "integer", "minimum": 1}, "tag": {"type": "string", "maxLength": 3}},
    "required": ["n"],
    "additionalProperties": False,
}
PROTOCOL = "2026-07-28"

type Ctx = ServerRequestContext[dict[str, Any]]
type CallHandler = Callable[[Ctx, CallToolRequestParams], Awaitable[CallToolResult]]


async def _list_tools(ctx: Ctx, params: PaginatedRequestParams | None) -> ListToolsResult:
    return ListToolsResult(tools=[Tool(name="count", description="Count to n.", input_schema=SCHEMA)])


async def _ok(ctx: Ctx, params: CallToolRequestParams) -> CallToolResult:
    return CallToolResult(content=[TextContent(text="ok")])


def _manager(call: CallHandler = _ok) -> StreamableHTTPSessionManager:
    """The door's shape: a low-level server with raw schemas and its own handlers, SDK input
    validation off (`get_tool_input_schema` answers None), stateless, JSON responses."""
    server: Server[dict[str, Any]] = Server(
        "pin", on_list_tools=_list_tools, on_call_tool=call, get_tool_input_schema=lambda name: None
    )
    return StreamableHTTPSessionManager(app=server, json_response=True, stateless=True)


def _app(manager: StreamableHTTPSessionManager, wrap: Callable[[ASGIApp], ASGIApp] | None = None) -> Starlette:
    endpoint: ASGIApp = StreamableHTTPASGIApp(manager)
    return Starlette(routes=[Route(PATH, endpoint=wrap(endpoint) if wrap else endpoint)])


@asynccontextmanager
async def _http(app: ASGIApp) -> AsyncGenerator[httpx2.AsyncClient]:
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test") as http:
        yield http


@asynccontextmanager
async def _client(call: CallHandler = _ok) -> AsyncGenerator[Client]:
    manager = _manager(call)
    async with manager.run(), _http(_app(manager)) as http:
        async with Client(streamable_http_client(URL, http_client=http)) as client:
            yield client


def _post_list() -> tuple[dict[str, Any], dict[str, str]]:
    """A raw 2026-07-28 `tools/list` POST: the envelope in `_meta` plus the routing headers."""
    body: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/list",
        "params": {
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": PROTOCOL,
                "io.modelcontextprotocol/clientCapabilities": {},
            }
        },
    }
    headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL,
        "Mcp-Method": "tools/list",
    }
    return body, headers


async def test_low_level_server_lists_raw_schemas() -> None:
    async with _client() as client:
        listed = await client.list_tools()
    assert [tool.name for tool in listed.tools] == ["count"]
    assert listed.tools[0].input_schema == SCHEMA
    assert listed.tools[0].description == "Count to n."


async def test_call_handler_can_return_a_tool_result() -> None:
    async def failing(ctx: Ctx, params: CallToolRequestParams) -> CallToolResult:
        return CallToolResult(is_error=True, content=[TextContent(text='{"error":"not_found"}')])

    async with _client(failing) as client:
        result = await client.call_tool("count", {"n": 1})
    assert result.is_error is True
    assert result.content == [TextContent(text='{"error":"not_found"}')]
    assert result.structured_content is None


async def test_sdk_leaves_argument_validation_to_the_handler() -> None:
    received: list[dict[str, Any] | None] = []

    async def recording(ctx: Ctx, params: CallToolRequestParams) -> CallToolResult:
        received.append(params.arguments)
        return CallToolResult(content=[TextContent(text="seen")])

    broken = {"n": "zero", "tag": "too long", "extra": True}  # wrong type, too long, unknown, nothing else
    async with _client(recording) as client:
        result = await client.call_tool("count", broken)
        unknown = await client.call_tool("no_such_tool", {})
    assert received == [broken, {}]  # an unknown tool name reaches the handler too: the door answers it
    assert result.is_error is False and unknown.is_error is False


async def test_request_headers_reach_the_call_handler() -> None:
    caller: ContextVar[str | None] = ContextVar("caller", default=None)
    seen: list[str | None] = []

    class Wrap:  # a class instance, not a function: Starlette's `Route` treats a function as a request handler
        def __init__(self, inner: ASGIApp) -> None:
            self.inner = inner

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            headers = dict(scope["headers"])
            token = caller.set(headers.get(b"authorization", b"").decode() or None)
            try:
                await self.inner(scope, receive, send)
            finally:
                caller.reset(token)

    async def reading(ctx: Ctx, params: CallToolRequestParams) -> CallToolResult:
        seen.append(caller.get())
        return CallToolResult(content=[TextContent(text="ok")])

    manager = _manager(reading)
    async with manager.run(), _http(_app(manager, Wrap)) as http:
        http.headers["Authorization"] = "Bearer t0ken"
        async with Client(streamable_http_client(URL, http_client=http)) as client:
            await client.call_tool("count", {"n": 1})
    assert seen == ["Bearer t0ken"]


async def test_stateless_json_responses() -> None:
    manager = _manager()
    body, headers = _post_list()
    async with manager.run(), _http(_app(manager)) as http:
        first = await http.post(PATH, json=body, headers=headers)
        second = await http.post(PATH, json={**body, "id": 2}, headers=headers)  # no session carried over
    for response in (first, second):
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/json"
        assert "mcp-session-id" not in response.headers
        assert response.json()["result"]["tools"][0]["inputSchema"] == SCHEMA
    assert second.json()["id"] == 2


async def test_client_runs_in_process() -> None:
    manager = _manager()
    async with manager.run(), _http(_app(manager)) as http:
        async with Client(streamable_http_client(URL, http_client=http)) as client:
            assert client.protocol_version == PROTOCOL
            assert (await client.call_tool("count", {"n": 2})).content == [TextContent(text="ok")]
        # A second, independent client on the same app needs no session from the first.
        async with Client(streamable_http_client(URL, http_client=http)) as again:
            assert [tool.name for tool in (await again.list_tools()).tools] == ["count"]


async def test_sdk_app_lifespan() -> None:
    """The answer the door relies on: the session manager MUST be running (`manager.run()` entered,
    for example from the app's lifespan) before it serves any request, and it runs once only."""
    manager = _manager()
    body, headers = _post_list()
    async with _http(_app(manager)) as http:
        with pytest.raises(RuntimeError, match="Task group is not initialized"):
            await http.post(PATH, json=body, headers=headers)
        async with manager.run():
            assert (await http.post(PATH, json=body, headers=headers)).status_code == 200
    with pytest.raises(RuntimeError, match="can only be called once"):
        async with manager.run():
            pass
