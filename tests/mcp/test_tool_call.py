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
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from mcp.types import TextContent
from pydantic import SecretStr
from sqlalchemy import event, text
from starlette.datastructures import Headers

from bast import Action, ActionCall, Bast, Context, Settings, _json
from bast._context import context, system
from bast.audit import AuditEntry
from bast.database import engine as bast_db
from bast.errors import Busy, PolicyDenied, RateLimited
from bast.events import on
from bast.hooks import get_hooks
from bast.mcp import PATH
from bast import doors as bast_doors
from bast.mcp import door
from bast.mcp.door import call_tool
from bast.models import registry
from bast.organizations import Membership
from bast.serialization import dumps
from tests.conftest import ALL_FEATURES
from tests.support.mcp import TOOLBOX, body, build_toolbox, error, http, mcp_client, running
from tests.support import shop_actions as _shop_actions  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registers once, outside any snapshot
from tests.support.caller_counts import count_request_queries
from tests.support.log_output import log_output
from tests.support.shop_models import Customer
from tests.test_caller_queries import World, bearer, make_user, make_world

SYSTEM = system("test")
SECRET = SecretStr("tool-door-tests-secret-key-at-least-32-bytes")
MINISHOP = "tests.apps.minishop"
URL = f"http://test{PATH}"
NO_HEADERS = Headers({})
PROTOCOL = "2026-07-28"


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


async def test_door_without_its_lifespan_is_unavailable(toolbox: Bast, caplog: pytest.LogCaptureFixture) -> None:
    """Served without ASGI lifespan events, the SDK's session manager never started: the door answers 503
    with REST's error body (not a bare 500), and logs what to fix."""
    payload, headers = _post_list()
    with caplog.at_level(logging.ERROR, logger="bast.mcp"):
        async with http(toolbox) as client:
            response = await client.post(PATH, json=payload, headers=headers)
    assert response.status_code == 503, response.text
    assert response.json() == {"error": {"code": "unavailable", "message": "Service unavailable", "details": None}}
    [record] = [record for record in caplog.records if record.name == "bast.mcp"]
    assert "lifespan" in record.getMessage()


@pytest.mark.parametrize(
    "origin",
    ["https://evil.example", "null", "https://127.0.0.1:8000", "http://127.0.0.1:8001", "http://127.0.0.1", "not a url"],
)
async def test_foreign_origin_is_refused(toolbox: Bast, origin: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A browser page on another origin cannot drive the door with the user's cookies or a local
    server's trust: a request whose `Origin` is not the app's own (`APP_URL`) is refused 403 before the
    SDK, whatever the method."""
    ran: list[str] = []

    async def recording(*args: Any, **kwargs: Any) -> Any:
        ran.append("call_tool")
        raise AssertionError("a foreign-origin request reached the tool handler")

    monkeypatch.setattr(door, "call_tool", recording)
    payload, headers = _post_list()
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "echo", "arguments": {"text": "x"}}}
    async with running(toolbox), http(toolbox) as client:
        listed = await client.post(PATH, json=payload, headers={**headers, "Origin": origin})
        legacy = await client.post(
            PATH, json=call, headers={"Accept": "application/json, text/event-stream", "Origin": origin}
        )
        got = await client.get(PATH, headers={"Origin": origin})
    for response in (listed, legacy, got):
        assert response.status_code == 403, response.text
        assert response.json() == {"error": {"code": "forbidden", "message": "Origin not allowed", "details": None}}
    assert ran == []


@pytest.mark.parametrize(
    ("app_url", "origin"),
    [
        ("http://127.0.0.1:8000", "http://127.0.0.1:8000"),
        ("https://Shop.Example/", "https://shop.example"),
        ("https://shop.example", "https://shop.example:443"),
        ("http://shop.example:80/app", "http://SHOP.example"),
        ("https://shop.example", None),
    ],
)
async def test_own_origin_or_none_is_served(settings: Settings, fresh_process: None, app_url: str, origin: str | None) -> None:
    app = build_toolbox(settings.model_copy(update={"app_url": app_url}))
    payload, headers = _post_list()
    if origin is not None:
        headers["Origin"] = origin
    async with running(app), http(app) as client:
        response = await client.post(PATH, json=payload, headers=headers)
    assert response.status_code == 200, response.text
    assert "echo" in {tool["name"] for tool in response.json()["result"]["tools"]}


MARKER = "SECRET-marker-hunter2"
INVALID_REQUEST = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
PARSE_ERROR = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
LEGACY = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
MODERN = {**LEGACY, "MCP-Protocol-Version": PROTOCOL}


def _echo_call(**envelope: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "echo", "arguments": {"text": MARKER}}} | envelope


@pytest.mark.parametrize("headers", [LEGACY, MODERN], ids=["legacy", "modern"])
@pytest.mark.parametrize(
    "envelope",
    [
        [_echo_call()],  # a batch
        _echo_call(method={"password": MARKER}),  # a method that is not a string
        _echo_call(method=None),
        {"jsonrpc": "2.0", "id": 1, "params": {"text": MARKER}},  # no method (a posted response, say)
        _echo_call(id={"token": MARKER}),  # an id that is neither a string nor an integer
        _echo_call(id=True),
        _echo_call(id=1.5),
        _echo_call(params=[MARKER]),  # params that are not an object
        _echo_call(params=MARKER),
        _echo_call(jsonrpc=MARKER),
        _echo_call(jsonrpc=None),
        MARKER,
        None,
    ],
    ids=lambda envelope: repr(envelope)[:40],
)
async def test_malformed_envelope_gets_a_fixed_answer(toolbox: Bast, headers: dict[str, str], envelope: Any) -> None:
    """A body that is not one JSON-RPC request or notification object is answered 400 with a fixed
    -32600, before the SDK, on either path: nothing of the input, and no validator's message (the SDK's
    legacy path echoes the input and the pydantic version)."""
    async with running(toolbox), http(toolbox) as client:
        response = await client.post(PATH, content=_json.dumps(envelope), headers=headers)
    assert response.status_code == 400, response.text
    assert response.json() == INVALID_REQUEST
    for leak in (MARKER, "input_value", "pydantic.dev", "pydantic"):
        assert leak not in response.text


@pytest.mark.parametrize("headers", [LEGACY, MODERN], ids=["legacy", "modern"])
@pytest.mark.parametrize(
    "content",
    [b"{not json", b"\xff", b""],
    ids=["broken", "not-utf8", "empty"],
)
async def test_unparsable_body_gets_a_fixed_parse_error(toolbox: Bast, headers: dict[str, str], content: bytes) -> None:
    async with running(toolbox), http(toolbox) as client:
        response = await client.post(PATH, content=content, headers=headers)
    assert response.status_code == 400, response.text
    assert response.json() == PARSE_ERROR


@pytest.mark.parametrize("headers", [LEGACY, MODERN], ids=["legacy", "modern"])
async def test_a_body_nested_past_the_json_depth_cap_gets_a_parse_error_naming_the_cap(
    toolbox: Bast, headers: dict[str, str]
) -> None:
    content = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":' + b"[" * 5000 + b"]" * 5000 + b"}"
    async with running(toolbox), http(toolbox) as client:
        response = await client.post(PATH, content=content, headers=headers)
    assert response.status_code == 400, response.text
    assert response.json() == {**PARSE_ERROR, "error": {**PARSE_ERROR["error"], "data": {"code": "bad_request", "max_depth": 64}}}


async def test_well_formed_envelopes_still_reach_the_sdk(toolbox: Bast) -> None:
    """The door reads the body to check it, then hands the very same bytes on: a request (string or
    integer id, no params), a notification, and a number too big for a float all arrive as sent."""
    big = 10**30
    calls = [
        _echo_call(id="call-1"),
        _echo_call(id=2**62),
        {"jsonrpc": "2.0", "id": 3, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    ]
    async with running(toolbox), http(toolbox) as client:
        answers = [await client.post(PATH, content=_json.dumps(call), headers=LEGACY) for call in calls]
        huge = await client.post(
            PATH,
            content=b'{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"echo","arguments":{"text":%d}}}' % big,
            headers=LEGACY,
        )
    assert [answer.status_code for answer in answers] == [200, 200, 200, 202]
    assert answers[0].json()["id"] == "call-1"
    assert _json.loads(answers[0].json()["result"]["content"][0]["text"]) == {"text": MARKER}
    assert answers[1].json()["id"] == 2**62
    assert answers[2].json() == {"jsonrpc": "2.0", "id": 3, "result": {}}
    found = _json.loads(huge.json()["result"]["content"][0]["text"])["error"]
    assert found["code"] == "validation_error"  # the integer reached the pipeline as sent, not as a float
    assert str(big) not in huge.text


@pytest.mark.parametrize("app_url", ["not a url", "http://localhost:99999", "ftp://x"])
@pytest.mark.parametrize("origin", ["null", "garbage", "file://", "match"])
async def test_origin_check_fails_closed_without_a_valid_app_url(
    settings: Settings, fresh_process: None, app_url: str, origin: str
) -> None:
    """An APP_URL with no origin of its own matches no Origin, not even one just as unparsable (`null` from a
    sandboxed iframe or a file: page) or the APP_URL itself: every request carrying an Origin is refused."""
    app = build_toolbox(settings.model_copy(update={"app_url": app_url}))
    payload, headers = _post_list()
    headers["Origin"] = app_url if origin == "match" else origin
    async with running(app), http(app) as client:
        refused = await client.post(PATH, json=payload, headers=headers)
        del headers["Origin"]
        served = await client.post(PATH, json=payload, headers=headers)
    assert refused.status_code == 403, refused.text
    assert refused.json() == {"error": {"code": "forbidden", "message": "Origin not allowed", "details": None}}
    assert served.status_code == 200, served.text


async def test_tool_call_runs_action_middleware(settings: Settings, fresh_process: None) -> None:
    seen: list[ActionCall] = []

    async def record(call: ActionCall, call_next: Callable[[], Awaitable[Any]]) -> Any:
        seen.append(call)
        return await call_next()

    app = build_toolbox(settings, action_middleware=[record])
    async with running(app), mcp_client(app) as client:
        result = await client.call_tool("echo", {"text": "hi"})
    assert body(result) == {"text": "hi"}
    [call] = seen
    assert (call.action, call.via, call.input) == ("echo", "tool", {"text": "hi"})
    assert call.client == "127.0.0.1"  # what httpx2's ASGITransport reports as the client


async def test_action_middleware_refusal_is_a_forbidden_tool_error(settings: Settings, fresh_process: None) -> None:
    async def refuse(call: ActionCall, call_next: Callable[[], Awaitable[Any]]) -> Any:
        raise PolicyDenied("no")

    app = build_toolbox(settings, action_middleware=[refuse])
    assert error(await call_tool("echo", {"text": "hi"}, NO_HEADERS, app.settings)) == {
        "code": "forbidden",
        "message": "no",
        "details": None,
    }


async def test_unknown_tool_is_a_tool_error(toolbox: Bast) -> None:
    result = await call_tool("hidden", {}, NO_HEADERS, toolbox.settings)
    assert result.is_error is True
    [item] = result.content
    assert isinstance(item, TextContent)
    assert _json.loads(item.text) == {"error": {"code": "not_found", "message": "Unknown tool", "details": None}}
    assert (await call_tool("no_such_tool", None, NO_HEADERS, toolbox.settings)).is_error is True


async def test_internal_spec_is_an_unknown_tool(toolbox: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defence in depth: a spec both marked and `internal` (refused when declared, and at startup) is not
    served by the door either."""
    from dataclasses import replace

    hooks = get_hooks()  # the door looks a tool up among those the app serves (`Hooks.tools`)
    tools = {name: replace(spec, internal=True) if name == "echo" else spec for name, spec in hooks.tools.items()}
    monkeypatch.setattr(hooks, "tools", tools)
    found = error(await call_tool("echo", {"text": "hi"}, NO_HEADERS, toolbox.settings))
    assert found == {"code": "not_found", "message": "Unknown tool", "details": None}


async def test_bad_arguments_are_a_validation_tool_error(toolbox: Bast) -> None:
    unknown = error(await call_tool("echo", {"text": "hi", "extra": "secret-input"}, NO_HEADERS, toolbox.settings))
    wrong = error(await call_tool("echo", {"text": ["secret-input"]}, NO_HEADERS, toolbox.settings))
    missing = error(await call_tool("echo", None, NO_HEADERS, toolbox.settings))
    for found in (unknown, wrong, missing):
        assert found["code"] == "validation_error"
        assert "secret-input" not in _json.dumps(found).decode()  # no input echoed
        assert all(isinstance(messages, list) for messages in found["details"].values())
    assert unknown["details"] == {"extra": [{"code": "extra_forbidden", "message": "Extra inputs are not permitted"}]}
    assert wrong["details"] == {"text": [{"code": "string_type", "message": "Input should be a valid string"}]}
    assert missing["details"] == {"text": [{"code": "missing", "message": "Field required"}]}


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
    assert found == {"code": "busy", "message": Busy.default_message, "details": {"retry_after": Busy.retry_after}}
    del Jammed


async def test_rate_limited_is_a_retryable_tool_error(settings: Settings, fresh_process: None) -> None:
    class Throttled(Action):
        """Refuse as the limiter would."""

        policy = "public"
        tool = True

        async def handle(self, ctx: Context) -> None:
            raise RateLimited(7)

    app = build_toolbox(settings)
    found = error(await call_tool("throttled", {}, NO_HEADERS, app.settings))
    assert found == {"code": "rate_limited", "message": "Too many requests", "details": {"retry_after": 7}}
    del Throttled


async def test_get_on_mcp_runs_nothing(toolbox: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    """The door is stateless and JSON-only, never pushing: anything but POST is answered 405 by the door
    itself, before the SDK (whose legacy path would hold a GET open as an empty event stream)."""
    ran: list[str] = []

    async def recording(*args: Any, **kwargs: Any) -> Any:
        ran.append("run_action")
        raise AssertionError("a non-POST request to /mcp ran an action")

    monkeypatch.setattr(bast_doors, "run_action", recording)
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

    class PeekCustomer(Action):
        """Read one customer of the caller's organization."""

        policy = "orders.list"
        mutates = False
        tool = True

        async def handle(self, ctx: Context, customer: Customer) -> dict[str, Any]:
            return {"name": customer.name}

    class ReadProbe(Action):
        """Say whether the transaction is read-only (PostgreSQL), then write if asked: refused."""

        policy = "orders.list"
        mutates = False
        tool = True

        async def handle(self, ctx: Context, write: str = "") -> dict[str, str | None]:
            postgres = ctx.session.get_bind().dialect.name == "postgresql"
            state = (await ctx.session.execute(text("SHOW transaction_read_only"))).scalar_one() if postgres else None
            if write:
                await ctx.session.execute(text(write))
            return {"read_only": state}

    @on("note.saved")
    async def count_audited(_: Any) -> None:
        async with context(actor=SYSTEM, org=None):
            probe.events.append(len(await AuditEntry.where(action="jot_note").get()))  # committed and audited by now

    del WhoAmI, PublicWho, AddCustomer, OddWrite, JotNote, StallTool, PeekCustomer, ReadProbe, count_audited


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
    assert _json.loads(result["content"][0]["text"]) == {"type": "user", "id": str(world.member), "organization_id": world.org}


CONCURRENT_CALLERS = 24


@pytest.mark.parametrize("path", ["modern", "legacy"])
async def test_concurrent_callers_each_see_their_own_actor(shop: Bast, world: World, path: str) -> None:
    """Many tool calls at once, each with its own bearer token, on the 2026-07-28 path (the SDK's client) and
    on the handshake-era legacy path (whose handler runs in the session manager's task group): each call
    runs as its own caller, never another request's."""
    users = [await make_user(f"caller{i}@x.io") for i in range(CONCURRENT_CALLERS)]
    async with context(actor=SYSTEM, org=None):
        for user in users:
            await Membership(user_id=user, organization_id=world.org, role="owner").save()

    async def modern(user: int) -> Any:
        async with mcp_client(shop, {**bearer(user), "X-Organization": str(world.org)}) as client:
            return body(await client.call_tool("who_am_i", {}))

    async def legacy(user: int) -> Any:
        payload = {"jsonrpc": "2.0", "id": user, "method": "tools/call", "params": {"name": "who_am_i", "arguments": {}}}
        headers = {
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-06-18",
            **bearer(user),
            "X-Organization": str(world.org),
        }
        async with http(shop) as client:
            response = await client.post(PATH, json=payload, headers=headers)
        assert response.status_code == 200, response.text
        return _json.loads(response.json()["result"]["content"][0]["text"])

    one = modern if path == "modern" else legacy
    async with running(shop):
        answers = await asyncio.gather(*(one(user) for user in users))
    assert [answer["id"] for answer in answers] == [str(user) for user in users]
    assert {answer["organization_id"] for answer in answers} == {world.org}


async def test_another_organizations_record_is_not_found(shop: Bast, world: World) -> None:
    """Through /mcp as through REST: a member of one organization naming another organization's record by id
    is told it does not exist, whether they ask in their own organization or claim the other one."""
    async with context(actor=SYSTEM, org=world.other_org):
        theirs = Customer(name="theirs", email="theirs@x.io")
        await theirs.save()
    async with context(actor=SYSTEM, org=world.org):
        mine = Customer(name="mine", email="mine@x.io")
        await mine.save()
    async with running(shop):
        async with mcp_client(shop, member(world)) as client:
            own = await client.call_tool("peek_customer", {"customer_id": mine.id})
            other = await client.call_tool("peek_customer", {"customer_id": theirs.id})
        async with mcp_client(shop, member(world, world.other_org)) as client:
            claimed = await client.call_tool("peek_customer", {"customer_id": theirs.id})
    assert body(own) == {"name": "mine"}
    assert error(other)["code"] == "not_found"
    assert "theirs" not in _json.dumps(error(other)).decode()
    assert error(claimed)["code"] == "forbidden"  # not a member of the other organization


POSTGRES = os.environ.get("TEST_DATABASE_URL", "").startswith("postgresql")


async def test_a_read_only_tool_runs_read_only_with_no_extra_statement(shop: Bast, world: World) -> None:
    """The MCP door asks for a read-only request session: the caller lookup begins the transaction
    read-only (PostgreSQL), so no `SET TRANSACTION` is sent."""
    sent: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        sent.append(statement)

    engine = shop.database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        result = await call_tool("read_probe", {}, Headers(member(world)), shop.settings)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert body(result) == {"read_only": "on" if POSTGRES else None}
    assert not [statement for statement in sent if "SET TRANSACTION" in statement.upper()]


@pytest.mark.parametrize(
    "write",
    [
        "WITH x AS (SELECT 1) INSERT INTO customers (name, email) SELECT 'X', 'x@x.io' FROM x",
        *(["SELECT nextval(pg_get_serial_sequence('customers', 'id'))"] if POSTGRES else []),
    ],
)
async def test_a_read_only_tool_that_writes_is_refused_and_audited(shop: Bast, world: World, write: str) -> None:
    refused = await call_tool("read_probe", {"write": write}, Headers(member(world)), shop.settings)
    assert refused.is_error is True
    after = await call_tool("add_customer", {"name": "Ada"}, Headers(member(world)), shop.settings)
    assert body(after)["name"] == "Ada"
    [entry] = await entries("read_probe")
    assert (entry.outcome, entry.error) == ("failed", "ConfigurationError")


async def test_an_internal_tool_error_is_logged_without_its_message(toolbox: Bast) -> None:
    """LOG_EXCEPTION_MESSAGES is off by default: the class and the raising frame are logged, the message is not."""
    with log_output() as out:
        result = await call_tool("boom", {}, NO_HEADERS, toolbox.settings)
    assert error(result)["code"] == "internal_error"
    out.assert_withheld("secret detail", "RuntimeError", 'toolbox.py", line')
