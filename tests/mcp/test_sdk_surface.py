"""Pins the parts of the official MCP SDK the tool door is built on (the `mcp` extra).

Each test asserts one thing the door relies on, against the installed SDK only (no Bast code): a
tiny low-level server behind the SDK's Streamable HTTP session manager, mounted in a Starlette app
and driven by the SDK's own client over `httpx2.ASGITransport` (no network). An SDK change that
breaks the door fails here first.
"""

from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import anyio
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, RequestBodyLimitMiddleware
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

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


def _app(manager: StreamableHTTPSessionManager) -> Starlette:
    endpoint: ASGIApp = StreamableHTTPASGIApp(manager)
    return Starlette(routes=[Route(PATH, endpoint=endpoint)])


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


@pytest.mark.parametrize("protocol", [PROTOCOL, "2025-06-18"])
async def test_call_handler_reads_the_requests_headers_from_its_context(protocol: str) -> None:
    """The door reads the caller's credentials from `ctx.request` (the Starlette request the transport
    attached to this message), on the 2026-07-28 path and on the legacy (handshake-era) stateless path,
    where the handler runs in the session manager's task group, not the request's task: each of many
    concurrent requests sees its own headers."""
    seen: list[tuple[str | None, str]] = []

    async def reading(ctx: Ctx, params: CallToolRequestParams) -> CallToolResult:
        assert isinstance(ctx.request, Request)
        tag = (params.arguments or {})["tag"]
        await anyio.sleep(0.01)  # let the other requests interleave
        seen.append((ctx.request.headers.get("authorization"), tag))
        return CallToolResult(content=[TextContent(text="ok")])

    manager = _manager(reading)

    async def call(http: httpx2.AsyncClient, i: int) -> None:
        params: dict[str, Any] = {"name": "count", "arguments": {"n": 1, "tag": str(i)}}
        headers = {"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {i}"}
        if protocol == PROTOCOL:
            params["_meta"] = {
                "io.modelcontextprotocol/protocolVersion": PROTOCOL,
                "io.modelcontextprotocol/clientCapabilities": {},
            }
            headers |= {"MCP-Protocol-Version": PROTOCOL, "Mcp-Method": "tools/call", "Mcp-Name": "count"}
        else:
            headers["MCP-Protocol-Version"] = protocol
        payload = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": params}
        response = await http.post(PATH, json=payload, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["result"]["content"] == [{"type": "text", "text": "ok"}]

    async with manager.run(), _http(_app(manager)) as http:
        async with anyio.create_task_group() as tg:
            for i in range(24):
                tg.start_soon(call, http, i)
    assert len(seen) == 24
    assert all(auth == f"Bearer {tag}" for auth, tag in seen), seen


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


async def test_legacy_path_echoes_a_malformed_envelope() -> None:
    """Why the door checks the JSON-RPC envelope itself, before the SDK: on the legacy (handshake-era) path
    the SDK answers a malformed envelope with its validator's message, which quotes the input and names the
    pydantic version. If this ever stops failing, the SDK has fixed it (the door's check can stay)."""
    manager = _manager()
    payload = {"jsonrpc": "2.0", "id": 1, "method": {"secret": "hunter2"}}
    headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}
    async with manager.run(), _http(_app(manager)) as http:
        response = await http.post(PATH, json=payload, headers=headers)
    assert response.status_code == 400
    assert "hunter2" in response.text and "pydantic.dev" in response.text


async def test_body_limit_middleware() -> None:
    """The door reuses the SDK's body limit before its own envelope check: a body past the limit, declared or
    streamed, is answered 413 "Request body too large"; one within it reaches the app whole, in one message."""
    received: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        received.append(await receive())
        await Response(status_code=204)(scope, receive, send)

    limited = RequestBodyLimitMiddleware(app, 10)

    async def streamed() -> AsyncIterator[bytes]:
        for chunk in (b"123456", b"789012"):
            yield chunk

    async with _http(limited) as http:
        declared = await http.post("/", content=b"x" * 11)
        chunked = await http.post("/", content=streamed())
        within = await http.post("/", content=b"0123456789")
    assert [(r.status_code, r.text) for r in (declared, chunked)] == [(413, "Request body too large")] * 2
    assert within.status_code == 204
    assert received == [{"type": "http.request", "body": b"0123456789", "more_body": False}]
    assert DEFAULT_MAX_REQUEST_BODY_SIZE == 4 * 1024 * 1024
