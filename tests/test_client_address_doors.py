"""The client address resolved through `TRUSTED_PROXIES` reaches every door's action: `ctx.client_address`,
`ActionCall.client_address`, the rate limiter's per-address counters, and `bast.middleware.client_address` in a
request middleware. Nothing without a network caller (a job, a `bast.context()` block) has one."""

import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.requests import Request
from starlette.websockets import WebSocket
from starlette.types import ASGIApp, Receive, Scope, Send

import bast
from bast import Action, ActionCall, Bast, Context, Job, RateLimit, Settings
from bast.database import engine as bast_db
from bast.errors import Unauthenticated
from bast.jobs import run_pending
from bast import middleware as bast_middleware
from bast.middleware import CallNext
from bast.models import registry
from bast.reports import Column, Report
from bast.testing import TestClient
from bast.testing.lifespan import running
from bast.testing.websocket import connect_realtime
from bast.views import Page, page
from tests.support.mcp import body, mcp_client
from tests.support.rate_limits import PROXY, SECRET

ADDRESS = "198.51.100.7"
FEATURES = ("database", "auth", "audit", "rate_limits", "jobs", "mcp", "realtime", "views", "reports")
PEER = (PROXY, 50000)

type Build = Callable[..., Any]


class Seen:
    """What the recording middlewares and the job saw."""

    calls: list[str | None] = []  # noqa: RUF012
    requests: list[str | None] = []  # noqa: RUF012
    jobs: list[str | None] = []  # noqa: RUF012
    follow_ups: list[str | None] = []  # noqa: RUF012
    reports: list[str | None] = []  # noqa: RUF012


async def record_call(call: ActionCall, call_next: CallNext) -> Any:
    Seen.calls.append(call.client_address)
    return await call_next()


class RecordRequest:
    """A Starlette-level request middleware reading the address with `bast.middleware.client_address`."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith("/api/ca/"):
            Seen.requests.append(bast_middleware.client_address(Request(scope)))
        await self.app(scope, receive, send)


def define() -> None:
    """The test's actions, job and page (inside the test's registry snapshots)."""

    class CaJob(Job):
        """Record the job's address."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            Seen.jobs.append(ctx.client_address)

    class CaWhoami(Action):
        """The caller's address."""

        policy = "public"
        mutates = False
        tool = True
        path = "/ca/whoami"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            return {"address": ctx.client_address}

    class CaLimited(Action):
        """Once a minute per address."""

        policy = "public"
        mutates = False
        path = "/ca/limited"
        rate_limits = (RateLimit("1/minute", by="ip"),)

        async def handle(self, ctx: Context) -> dict[str, Any]:
            return {"address": ctx.client_address}

    class CaQueue(Action):
        """Queue `CaJob`."""

        policy = "public"
        path = "/ca/queue"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            await CaJob.dispatch()
            return {"address": ctx.client_address}

    class CaRefuse(Action):
        """Refuse, with a follow-up that records its address."""

        policy = "public"
        path = "/ca/refuse"

        async def handle(self, ctx: Context) -> None:
            async def follow_up(own: Context) -> None:
                Seen.follow_ups.append(own.client_address)

            raise Unauthenticated("refused").after_rollback(follow_up, actor=bast.system("t"), label="ca.follow_up")

    class CaReport(Report):
        """Record the report's address."""

        policy = "public"
        columns = (Column("n", type="integer"),)

        async def query(self, ctx: Context) -> list[dict[str, Any]]:
            Seen.reports.append(ctx.client_address)
            return []

    class CaRunsReport(Action):
        """Run `CaReport` from a served action."""

        policy = "public"
        mutates = False
        path = "/ca/runs-report"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            await CaReport.run()
            return {"address": ctx.client_address}

    @page("/ca/page")
    async def ca_page(page: Page) -> Any:  # pyright: ignore[reportUnusedFunction]
        return await page.render("ca.txt", result=await page.run("ca_whoami"))

    del CaWhoami, CaLimited, CaQueue, CaRefuse, CaRunsReport


@pytest.fixture
async def build(tmp_path: Path, fresh_process: None) -> AsyncIterator[Build]:
    """`async with build(**settings) as (app, client)`: an app with every door, the test's actions, the recording
    middlewares, its tables made; the client's transport reports the trusted-proxy address `PROXY`."""
    Seen.calls, Seen.requests, Seen.jobs, Seen.follow_ups, Seen.reports = [], [], [], [], []
    define()
    templates = Path.cwd() / "templates"
    templates.mkdir(exist_ok=True)
    (templates / "ca.txt").write_text("{{ result.address }}")

    @asynccontextmanager
    async def make(*, serve: bool = True, **settings: Any) -> AsyncIterator[tuple[Bast, httpx.AsyncClient | None]]:
        """`serve=False`: the app is built and its tables made, but not run (a `TestClient` runs it)."""
        url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/client_address.db"
        options: dict[str, Any] = {
            "database_url": url,
            "app_key": SECRET,
            "rate_limit_store": "memory",
            "realtime_broker": "memory",
            "queue_driver": "memory",
            **settings,
        }
        app = Bast(
            features=FEATURES, settings=Settings(**options), action_middleware=[record_call], middleware=[RecordRequest]
        )
        async with app.database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        transport = httpx.ASGITransport(app=app, client=PEER)
        try:
            if not serve:
                yield app, None
            else:
                async with running(app), httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    yield app, client
        finally:
            async with app.database.engine.begin() as conn:
                await conn.run_sync(registry.metadata.drop_all)
            await app.database.engine.dispose()
            bast_db.reset()

    yield make


def forwarded(value: str) -> dict[str, str]:
    return {"X-Forwarded-For": value}


async def rest(client: httpx.AsyncClient, headers: dict[str, str], path: str = "/api/ca/whoami") -> Any:
    response = await client.post(path, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["address"]


async def graphql(client: httpx.AsyncClient, headers: dict[str, str]) -> Any:
    response = await client.post("/graphql", json={"query": "{ caWhoami }"}, headers=headers)
    assert response.status_code == 200, response.text
    assert "errors" not in response.json(), response.text
    return response.json()["data"]["caWhoami"]["address"]


# --- every door ------------------------------------------------------------------------------------------


async def test_rest_answers_the_forwarded_client(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        assert await rest(client, forwarded(ADDRESS)) == ADDRESS


async def test_graphql_answers_the_forwarded_client(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        assert await graphql(client, forwarded(ADDRESS)) == ADDRESS


async def test_an_mcp_tool_call_answers_the_forwarded_client(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (app, _), mcp_client(app, forwarded(ADDRESS)) as tools:
        result = await tools.call_tool("ca_whoami", {})
    assert body(result) == {"address": ADDRESS}


async def test_a_realtime_call_answers_the_forwarded_client(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (app, _):
        async with connect_realtime(app, "/realtime", headers=forwarded(ADDRESS), client=PEER) as socket:
            assert (await socket.auth())["type"] == "ready"
            answer = await socket.call("ca_whoami")
    assert answer["type"] == "result", answer
    assert answer["data"] == {"address": ADDRESS}


async def test_a_page_action_answers_the_forwarded_client(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        response = await client.get("/ca/page", headers=forwarded(ADDRESS))
    assert response.status_code == 200, response.text
    assert response.text == ADDRESS


# --- which address -----------------------------------------------------------------------------------------


async def test_an_untrusted_peer_is_the_address_whatever_it_forwards(build: Build) -> None:
    async with build() as (_, client):
        assert await rest(client, forwarded(ADDRESS)) == PROXY
        assert await graphql(client, forwarded(ADDRESS)) == PROXY


async def test_a_spoofed_entry_left_of_the_proxy_s_is_ignored(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        assert await rest(client, forwarded(f"6.6.6.6, {ADDRESS}")) == ADDRESS


async def test_the_forwarded_header_when_configured_and_x_forwarded_for_ignored(build: Build) -> None:
    async with build(trusted_proxies=PROXY, trusted_proxy_header="forwarded") as (_, client):
        assert await rest(client, {"Forwarded": f"for={ADDRESS}"}) == ADDRESS
        assert await rest(client, forwarded(ADDRESS)) == PROXY


# --- action middleware, the limiter, request middleware -----------------------------------------------------


async def test_action_middleware_sees_the_same_address_as_the_action(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        assert await rest(client, forwarded(ADDRESS)) == ADDRESS
    assert Seen.calls == [ADDRESS]


async def test_a_per_address_limit_counts_the_forwarded_client(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        assert await rest(client, forwarded("198.51.100.1"), "/api/ca/limited") == "198.51.100.1"
        assert await rest(client, forwarded("198.51.100.2"), "/api/ca/limited") == "198.51.100.2"  # its own counter
        again = await client.post("/api/ca/limited", headers=forwarded("198.51.100.1"))
    assert again.status_code == 429


async def test_request_middleware_reads_the_same_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        assert await rest(client, forwarded(ADDRESS)) == ADDRESS
    assert Seen.requests == [ADDRESS]


async def test_a_failed_action_s_follow_up_has_the_request_s_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        response = await client.post("/api/ca/refuse", headers=forwarded(ADDRESS))
    assert response.status_code == 401, response.text
    assert Seen.follow_ups == [ADDRESS]


# --- no network caller ---------------------------------------------------------------------------------------


async def test_a_job_queued_by_a_request_has_no_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        assert await rest(client, forwarded(ADDRESS), "/api/ca/queue") == ADDRESS
        assert await run_pending() == 1
    assert Seen.jobs == [None]


async def test_a_context_block_has_no_address() -> None:
    async with bast.context(actor=bast.system("t"), org=None) as ctx:
        assert ctx.client_address is None


async def test_a_report_run_by_a_served_action_has_no_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        assert await rest(client, forwarded(ADDRESS), "/api/ca/runs-report") == ADDRESS
    assert Seen.reports == [None]


@pytest.mark.parametrize("acting", ["client", "system"])
async def test_a_test_client_internal_call_has_no_address(build: Build, acting: str) -> None:
    """`TestClient.call(via="internal")`, as the client itself or a `bast.system` actor: no network caller."""
    async with build(trusted_proxies=PROXY, serve=False) as (app, _), TestClient(app) as test_client:
        caller = test_client if acting == "client" else test_client.as_system()
        result = await caller.call("ca_whoami", via="internal")
    assert result.ok() == {"address": None}


# --- the limiter cannot be dodged with a forged header ------------------------------------------------------


async def test_with_no_trusted_proxy_a_forged_header_does_not_open_a_new_counter(build: Build) -> None:
    async with build() as (_, client):
        assert await rest(client, forwarded("198.51.100.1"), "/api/ca/limited") == PROXY
        again = await client.post("/api/ca/limited", headers=forwarded("198.51.100.2"))
    assert again.status_code == 429, again.text


async def test_a_changed_spoofed_entry_left_of_the_real_address_does_not_open_a_new_counter(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        assert await rest(client, forwarded(f"6.6.6.6, {ADDRESS}"), "/api/ca/limited") == ADDRESS
        again = await client.post("/api/ca/limited", headers=forwarded(f"6.6.6.7, {ADDRESS}"))
    assert again.status_code == 429, again.text


# --- door by trust mode ---------------------------------------------------------------------------------------

DOORS = ("rest", "graphql", "mcp", "realtime", "page")


async def through(door: str, app: Bast, client: httpx.AsyncClient, headers: dict[str, str]) -> Any:
    """The address `ca_whoami` answers through `door` (the MCP client's own transport reports `PROXY` too)."""
    if door == "rest":
        return await rest(client, headers)
    if door == "graphql":
        return await graphql(client, headers)
    if door == "mcp":
        async with mcp_client(app, headers) as tools:
            return body(await tools.call_tool("ca_whoami", {}))["address"]
    if door == "realtime":
        async with connect_realtime(app, "/realtime", headers=headers, client=PEER) as socket:
            assert (await socket.auth())["type"] == "ready"
            answer = await socket.call("ca_whoami")
        assert answer["type"] == "result", answer
        return answer["data"]["address"]
    response = await client.get("/ca/page", headers=headers)
    assert response.status_code == 200, response.text
    return response.text


@pytest.mark.parametrize("door", DOORS)
async def test_every_door_ignores_the_header_of_an_untrusted_peer(build: Build, door: str) -> None:
    async with build() as (app, client):
        assert await through(door, app, client, forwarded(ADDRESS)) == PROXY


@pytest.mark.parametrize("door", DOORS)
async def test_every_door_reads_the_forwarded_header_when_configured(build: Build, door: str) -> None:
    headers = {"Forwarded": f'for="{ADDRESS}";proto=https;host="a,for=6.6.6.6"', "X-Forwarded-For": "6.6.6.6"}
    async with build(trusted_proxies=PROXY, trusted_proxy_header="forwarded") as (app, client):
        assert await through(door, app, client, headers) == ADDRESS


# --- bast.middleware.client_address ---------------------------------------------------------------------------


async def _receive() -> Any:
    raise AssertionError("not read")


async def _send(message: Any) -> None:
    raise AssertionError("not sent")


async def test_middleware_client_address_reads_a_websocket(build: Build) -> None:
    async with build(trusted_proxies=PROXY):
        scope = {"type": "websocket", "path": "/realtime", "client": PEER, "headers": [(b"x-forwarded-for", ADDRESS.encode())]}
        assert bast_middleware.client_address(WebSocket(scope, _receive, _send)) == ADDRESS


async def test_middleware_client_address_is_none_with_no_peer(build: Build) -> None:
    async with build(trusted_proxies=PROXY):
        headers = [(b"x-forwarded-for", ADDRESS.encode())]
        assert bast_middleware.client_address(Request({"type": "http", "client": None, "headers": headers})) is None
        assert bast_middleware.client_address(WebSocket({"type": "websocket", "client": None, "headers": headers}, _receive, _send)) is None
