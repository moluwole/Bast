"""The MCP tool door: `tools/call` runs the marked action through `run_action` (via "tool"), with
REST's caller resolution, transaction, audit, events and error codes.

Two apps: the kernel-only toolbox (tests/apps/toolbox.py) through the SDK's own client in process,
and `call_tool` directly for its error cases; and the minishop with every feature plus `mcp`, with
tools marked in this module, where credentials, organizations, the audit log or the database count.
"""

import asyncio
import logging
import os
import sys
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
import orjson
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, TextContent
from pydantic import SecretStr
from starlette.datastructures import Headers

from bast import Action, Bast, Context, Settings, policies
from bast._context import context, system
from bast.audit import AuditEntry
from bast.database import engine as bast_db
from bast.errors import Busy
from bast.events import on
from bast.hooks import get_hooks
from bast.mcp import PATH
from bast.mcp import door
from bast.mcp.door import call_tool
from bast.models import registry
from bast.serialization import dumps
from tests.conftest import ALL_FEATURES
from tests.support import shop_actions as _shop_actions  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registers once, outside any snapshot
from tests.support.caller_counts import count_request_queries
from tests.support.shop_models import Customer
from tests.test_caller_queries import World, bearer, make_world

SYSTEM = system("test")
SECRET = SecretStr("tool-door-tests-secret-key-at-least-32-bytes")
TOOLBOX = "tests.apps.toolbox"
MINISHOP = "tests.apps.minishop"
URL = f"http://test{PATH}"
NO_HEADERS = Headers({})
PROTOCOL = "2026-07-28"


# --- running an app ---------------------------------------------------------------------------------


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


def _post_list(host: str | None = None) -> tuple[dict[str, Any], dict[str, str]]:
    payload: dict[str, Any] = {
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
    headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": PROTOCOL, "Mcp-Method": "tools/list"}
    if host is not None:
        headers["Host"] = host
    return payload, headers


# --- the toolbox (no database) ----------------------------------------------------------------------


def build_toolbox(settings: Settings) -> Bast:
    """The toolbox app, its module imported afresh (inside the test's registry snapshots)."""
    sys.modules.pop(TOOLBOX, None)
    # Registered for good when another test module imported the toolbox at collection; the policy
    # snapshot restores it after the test.
    policies._policies.pop("toolbox.refused", None)  # pyright: ignore[reportPrivateUsage]
    kernel = settings.model_copy(update={"database_url": None, "app_key": None})
    return Bast(modules=[TOOLBOX], features=("mcp",), settings=kernel)


@pytest.fixture
def toolbox(settings: Settings, fresh_process: None) -> Bast:
    return build_toolbox(settings)


async def test_tools_list_over_http(toolbox: Bast) -> None:
    async with running(toolbox), mcp_client(toolbox) as client:
        listed = await client.list_tools()
    assert {tool.name for tool in listed.tools} == {"echo", "note", "boom", "refused", "odd"}


async def test_call_returns_what_rest_returns(toolbox: Bast) -> None:
    async with running(toolbox), mcp_client(toolbox) as client:
        result = await client.call_tool("echo", {"text": "hi"})
    assert result.is_error is False
    assert result.content == [TextContent(text=dumps({"text": "hi"}).decode())]


async def test_door_serves_after_a_restart(toolbox: Bast) -> None:
    """The SDK's session manager runs once: each lifespan of the same app gets a fresh one."""
    for _ in range(2):
        async with running(toolbox), mcp_client(toolbox) as client:
            assert body(await client.call_tool("echo", {"text": "again"})) == {"text": "again"}


async def test_door_answers_any_host(toolbox: Bast) -> None:
    """DNS-rebinding protection is off at /mcp, as REST checks no Host either: pinned, so an SDK default
    that turned it on is noticed."""
    payload, headers = _post_list(host="tools.example.org")
    async with running(toolbox), http(toolbox) as client:
        response = await client.post(PATH, json=payload, headers=headers)
    assert response.status_code == 200, response.text
    assert {tool["name"] for tool in response.json()["result"]["tools"]} == {"echo", "note", "boom", "refused", "odd"}


async def test_unknown_tool_is_a_tool_error(toolbox: Bast) -> None:
    result = await call_tool("hidden", {}, NO_HEADERS, toolbox.settings)
    assert result.is_error is True
    [item] = result.content
    assert isinstance(item, TextContent)
    assert orjson.loads(item.text) == {"error": {"code": "not_found", "message": "Unknown tool", "details": None}}
    assert (await call_tool("no_such_tool", None, NO_HEADERS, toolbox.settings)).is_error is True


async def test_bad_arguments_are_a_validation_tool_error(toolbox: Bast) -> None:
    unknown = error(await call_tool("echo", {"text": "hi", "extra": "secret-input"}, NO_HEADERS, toolbox.settings))
    wrong = error(await call_tool("echo", {"text": ["secret-input"]}, NO_HEADERS, toolbox.settings))
    missing = error(await call_tool("echo", None, NO_HEADERS, toolbox.settings))
    for found in (unknown, wrong, missing):
        assert found["code"] == "validation_error"
        assert "secret-input" not in orjson.dumps(found).decode()  # no input echoed
        for detail in found["details"]:
            assert set(detail) == {"type", "loc", "msg"}
    assert [detail["loc"] for detail in unknown["details"]] == [["extra"]]
    assert [detail["loc"] for detail in wrong["details"]] == [["text"]]
    assert [(detail["loc"], detail["type"]) for detail in missing["details"]] == [(["text"], "missing")]


async def test_policy_denied_is_a_forbidden_tool_error(toolbox: Bast) -> None:
    assert error(await call_tool("refused", {}, NO_HEADERS, toolbox.settings))["code"] == "forbidden"


async def test_internal_error_never_shows_its_message(toolbox: Bast, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR, logger="bast.mcp"):
        result = await call_tool("boom", {}, NO_HEADERS, toolbox.settings)
    assert error(result) == {"code": "internal_error", "message": "Internal server error", "details": None}
    assert "secret detail" not in result.model_dump_json()
    [record] = [record for record in caplog.records if record.name == "bast.mcp"]
    assert record.exc_info is not None and "secret detail" in str(record.exc_info[1])


async def test_busy_is_a_retryable_tool_error(settings: Settings, fresh_process: None) -> None:
    class Jammed(Action):
        """Find the database busy."""

        policy = "public"
        tool = True

        async def handle(self, ctx: Context) -> None:
            raise Busy()

    app = build_toolbox(settings)
    found = error(await call_tool("jammed", {}, NO_HEADERS, app.settings))
    assert found == {"code": "busy", "message": Busy.default_message, "details": None}
    del Jammed


async def test_get_on_mcp_runs_nothing(toolbox: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    """The door is stateless and JSON-only, never pushing: anything but POST is answered 405 by the door
    itself, before the SDK (whose legacy path would hold a GET open as an empty event stream)."""
    ran: list[str] = []

    async def recording(*args: Any, **kwargs: Any) -> Any:
        ran.append("run_action")
        raise AssertionError("a non-POST request to /mcp ran an action")

    monkeypatch.setattr(door, "run_action", recording)
    stream = "application/json, text/event-stream"
    async with running(toolbox), http(toolbox) as client:
        bare = client.build_request("GET", PATH)
        del bare.headers["accept"]
        requests = [
            bare,  # no Accept header
            client.build_request("GET", PATH, headers={"Accept": "*/*"}),
            client.build_request("GET", PATH, headers={"Accept": "text/event-stream"}),
            client.build_request("GET", PATH, headers={"Accept": "application/json"}),
            client.build_request("GET", PATH, headers={"Accept": stream, "MCP-Protocol-Version": PROTOCOL}),
            client.build_request("DELETE", PATH, headers={"Accept": stream}),
            client.build_request("PUT", PATH, headers={"Accept": stream}),
        ]
        answers = [await asyncio.wait_for(client.send(request), timeout=3) for request in requests]
    for request, answer in zip(requests, answers, strict=True):
        assert (answer.status_code, answer.headers.get("allow")) == (405, "POST"), (request.method, request.headers)
    assert ran == []


# --- the minishop with every feature (database, auth, organizations, audit) ----------------------------


@dataclass
class Probe:
    """What the test tools report back, and the switch that holds `Stall` open."""

    stalled: asyncio.Event = field(default_factory=asyncio.Event)
    events: list[int] = field(default_factory=lambda: list[int]())


def _define_tools(probe: Probe) -> None:
    """Tools for the minishop app, registered inside the test's registry snapshot."""

    class WhoAmI(Action):
        """Who is calling, in which organization."""

        policy = "orders.list"
        mutates = False
        tool = True

        async def handle(self, ctx: Context) -> dict[str, Any]:
            return {"type": ctx.actor.type, "id": ctx.actor.id, "organization_id": ctx.organization_id}

    class PublicWho(Action):
        """Who is calling (public)."""

        policy = "public"
        mutates = False
        tool = True

        async def handle(self, ctx: Context) -> dict[str, Any]:
            return {"type": ctx.actor.type, "organization_id": ctx.organization_id}

    class AddCustomer(Action):
        """Add a customer."""

        policy = "orders.create"
        tool = True

        async def handle(self, ctx: Context, name: str) -> Customer:
            customer = Customer(name=name, email=f"{name}@x.io")
            await customer.save()
            return customer

    class OddWrite(Action):
        """Change something, then return what cannot be rendered."""

        policy = "public"
        tool = True

        async def handle(self, ctx: Context) -> object:
            return object()

    class JotNote(Action):
        """Save a note."""

        policy = "public"
        tool = True

        async def handle(self, ctx: Context, text: str) -> dict[str, str]:
            ctx.emit("note.saved", {"text": text})
            return {"saved": text}

    class StallTool(Action):
        """Save a customer, then wait until cancelled."""

        policy = "orders.create"
        tool = True

        async def handle(self, ctx: Context) -> None:
            await Customer(name="stalled", email="stalled@x.io").save()
            probe.stalled.set()
            await asyncio.Event().wait()

    @on("note.saved")
    async def count_audited(_: Any) -> None:
        async with context(actor=SYSTEM, org=None):
            probe.events.append(len(await AuditEntry.where(action="jot_note").get()))  # committed and audited by now

    del WhoAmI, PublicWho, AddCustomer, OddWrite, JotNote, StallTool, count_audited


@pytest.fixture
def probe() -> Probe:
    return Probe()


@pytest.fixture
async def shop(tmp_path: Path, probe: Probe) -> AsyncIterator[Bast]:
    """tests/apps/minishop.py with every feature and `mcp`, plus the tools above."""
    sys.modules.pop(MINISHOP, None)
    _define_tools(probe)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/tools.db"
    app = Bast(
        modules=[MINISHOP],
        features=(*ALL_FEATURES, "mcp"),
        settings=Settings(database_url=url, app_key=SECRET),
    )
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield app
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


@pytest.fixture
async def world(shop: Bast) -> World:
    return await make_world()


def member(world: World, org: int | None = None) -> dict[str, str]:
    return {**bearer(world.member), "X-Organization": str(world.org if org is None else org)}


async def entries(action: str) -> list[AuditEntry]:
    async with context(actor=SYSTEM, org=None):
        return await AuditEntry.where(action=action).order_by("id").get()


async def customer_names(org: int) -> set[str]:
    async with context(actor=SYSTEM, org=org):
        return {customer.name for customer in await Customer.query().get()}


def checked_out(app: Bast) -> int:
    return app.database.engine.pool.checkedout()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]


async def test_credentials_as_on_rest(shop: Bast, world: World) -> None:
    async with running(shop):
        async with mcp_client(shop, member(world)) as client:
            as_member = body(await client.call_tool("who_am_i", {}))
        async with mcp_client(shop, {"X-API-Key": world.key}) as client:
            as_key = body(await client.call_tool("who_am_i", {}))
        async with mcp_client(shop, {"Authorization": "Bearer not-a-token"}) as client:
            bad = error(await client.call_tool("who_am_i", {}))
        async with mcp_client(shop, member(world, world.other_org)) as client:
            elsewhere = error(await client.call_tool("who_am_i", {}))
    assert as_member == {"type": "user", "id": str(world.member), "organization_id": world.org}
    assert as_key["type"] == "api_key" and as_key["organization_id"] == world.org
    assert bad["code"] == "unauthenticated"
    assert elsewhere["code"] == "forbidden"


async def test_public_action_ignores_the_organization_header(shop: Bast, world: World) -> None:
    anonymous = await call_tool("public_who", {}, Headers({"X-Organization": str(world.org)}), shop.settings)
    signed_in = await call_tool("public_who", {}, Headers(member(world)), shop.settings)
    bad = await call_tool("public_who", {}, Headers({"Authorization": "Bearer nope"}), shop.settings)
    assert body(anonymous) == {"type": "anonymous", "organization_id": None}
    assert body(signed_in) == {"type": "user", "organization_id": None}
    assert error(bad)["code"] == "unauthenticated"


async def test_mutating_tool_call_is_audited_once_via_tool(shop: Bast, world: World) -> None:
    created = await call_tool("add_customer", {"name": "Ada"}, Headers(member(world)), shop.settings)
    assert body(created)["name"] == "Ada"
    [entry] = await entries("add_customer")
    assert (entry.via, entry.actor_type, entry.actor_id, entry.outcome) == ("tool", "user", str(world.member), "succeeded")
    assert entry.organization_id == world.org
    read = await call_tool("who_am_i", {}, Headers(member(world)), shop.settings)
    assert read.is_error is False
    assert await entries("who_am_i") == []


async def test_refused_caller_is_audited_via_tool(shop: Bast, world: World) -> None:
    refused = await call_tool("add_customer", {"name": "Ada"}, Headers({"Authorization": "Bearer nope"}), shop.settings)
    assert error(refused)["code"] == "unauthenticated"
    [entry] = await entries("add_customer")
    assert (entry.outcome, entry.via, entry.error) == ("denied", "tool", "Unauthenticated")


async def test_unrenderable_result_is_an_internal_tool_error(shop: Bast, world: World) -> None:
    result = await call_tool("odd_write", {}, NO_HEADERS, shop.settings)
    assert error(result) == {"code": "internal_error", "message": "Internal server error", "details": None}
    [entry] = await entries("odd_write")
    assert (entry.outcome, entry.via) == ("failed", "tool")


async def test_events_dispatch_after_a_tool_call(shop: Bast, probe: Probe) -> None:
    result = await call_tool("jot_note", {"text": "hello"}, NO_HEADERS, shop.settings)
    assert body(result) == {"saved": "hello"}
    assert probe.events == [1]  # ran once, after the action committed and was audited


async def test_cancelled_tool_call_is_rolled_back_and_audited(
    shop: Bast, world: World, probe: Probe, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = get_hooks().session
    assert provider is not None
    released: list[bool] = []
    original: Callable[[], Awaitable[None]] = provider.release_request

    async def spy() -> None:
        released.append(True)
        await original()

    monkeypatch.setattr(provider, "release_request", spy)
    task = asyncio.create_task(call_tool("stall_tool", {}, Headers(member(world)), shop.settings))
    await asyncio.wait_for(probe.stalled.wait(), timeout=10)
    assert checked_out(shop) == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert released and checked_out(shop) == 0
    assert await customer_names(world.org) == set()
    [entry] = await entries("stall_tool")
    assert (entry.outcome, entry.error, entry.via) == ("failed", "CancelledError", "tool")


async def test_one_connection_per_tool_call(shop: Bast, world: World) -> None:
    headers = Headers(member(world))
    with count_request_queries(shop.database.engine) as counts:
        result = await call_tool("add_customer", {"name": "Ada"}, headers, shop.settings)
    assert result.is_error is False, result
    assert counts.checkouts == 1 and counts.transactions == 2  # caller lookup + action, then the audit entry
    assert checked_out(shop) == 0


async def test_credentials_reach_a_handshake_era_client(shop: Bast, world: World) -> None:
    """A client on a handshake-era protocol version takes the SDK's legacy stateless path, which runs the
    handler in the session manager's task group: the request's headers still reach it."""
    payload: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "who_am_i", "arguments": {}},
    }
    headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18", **member(world)}
    async with running(shop), http(shop) as client:
        response = await client.post(PATH, json=payload, headers=headers)
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result.get("isError") is not True, result
    assert orjson.loads(result["content"][0]["text"]) == {"type": "user", "id": str(world.member), "organization_id": world.org}
