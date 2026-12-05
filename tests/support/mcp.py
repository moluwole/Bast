"""Helpers for tests that drive the MCP door: run an app's lifespan, talk to it with the SDK's client, read tool results."""

import asyncio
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

TOOLBOX = "tests.apps.toolbox"
URL = f"http://test{PATH}"


@asynccontextmanager
async def running(app: Bast) -> AsyncGenerator[None]:
    """`app`'s lifespan, as an ASGI server runs it: started in a task of its own, shut down on exit."""
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    sent: list[dict[str, Any]] = []
    started = asyncio.Event()

    async def receive() -> dict[str, Any]:
        return await inbox.get()

    async def send(message: Mapping[str, Any]) -> None:
        sent.append(dict(message))
        if message["type"].startswith("lifespan.startup."):
            started.set()

    task = asyncio.create_task(app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, receive, send))
    await inbox.put({"type": "lifespan.startup"})
    await asyncio.wait_for(started.wait(), timeout=10)
    assert sent[-1]["type"] == "lifespan.startup.complete", sent
    try:
        yield
    finally:
        await inbox.put({"type": "lifespan.shutdown"})
        await asyncio.wait_for(task, timeout=10)
        assert sent[-1]["type"] == "lifespan.shutdown.complete", sent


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


def build_toolbox(settings: Settings, action_middleware: Sequence[object] | None = None) -> Bast:
    """The toolbox app, its module imported afresh (inside the test's registry snapshots)."""
    sys.modules.pop(TOOLBOX, None)
    # Registered for good when another test module imported the toolbox at collection; the policy
    # snapshot restores it after the test.
    policies._policies.pop("toolbox.refused", None)  # pyright: ignore[reportPrivateUsage]
    kernel = settings.model_copy(update={"database_url": None, "app_key": None})
    return Bast(modules=[TOOLBOX], features=("mcp",), settings=kernel, action_middleware=action_middleware)
