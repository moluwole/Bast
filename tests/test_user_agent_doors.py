"""The caller's User-Agent reaches every door's action as `ctx.user_agent` (17tnw2bu95x, item 5): REST, GraphQL, MCP,
the realtime WebSocket (its handshake's header) and pages, cut to `bast.change_log.USER_AGENT_LENGTH` (256) characters.
A missing or empty header is None, and so is everything without a network caller: a job, a `bast.context()` block, an
internal call. A child context and a failed action's follow-up see the request's."""

import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

import bast
from bast import Action, Bast, Context, Job, Settings
from bast._context import child_context
from bast.change_log import USER_AGENT_LENGTH
from bast.database import Database
from bast.database import engine as bast_db
from bast.errors import Unauthenticated
from bast.jobs import run_pending
from bast.models import registry
from bast.organizations import Organization
from bast.testing import TestClient
from bast.testing.lifespan import running
from bast.testing.websocket import connect_realtime
from bast.views import Page, page
from tests.support.mcp import body, mcp_client
from tests.support.rate_limits import SECRET

AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) BastTest/1.0"
FEATURES = ("database", "auth", "audit", "jobs", "mcp", "realtime", "views")

type Build = Callable[..., Any]


class Seen:
    jobs: list[str | None] = []  # noqa: RUF012
    follow_ups: list[str | None] = []  # noqa: RUF012


def define() -> None:
    class UaJob(Job):
        """Record the job's user agent."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            Seen.jobs.append(ctx.user_agent)

    class UaWhoami(Action):
        """The caller's user agent."""

        policy = "public"
        mutates = False
        tool = True
        path = "/ua/whoami"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            return {"agent": ctx.user_agent}

    class UaQueue(Action):
        """Queue `UaJob`."""

        policy = "public"
        path = "/ua/queue"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            await UaJob.dispatch()
            return {"agent": ctx.user_agent}

    class UaRefuse(Action):
        """Refuse, with a follow-up that records its user agent."""

        policy = "public"
        path = "/ua/refuse"

        async def handle(self, ctx: Context) -> None:
            async def follow_up(own: Context) -> None:
                Seen.follow_ups.append(own.user_agent)

            raise Unauthenticated("refused").after_rollback(follow_up, actor=bast.system("t"), label="ua.follow_up")

    @page("/ua/page")
    async def ua_page(page: Page) -> Any:  # pyright: ignore[reportUnusedFunction]
        return await page.render("ua.txt", result=await page.run("ua_whoami"))

    del UaWhoami, UaQueue, UaRefuse


@pytest.fixture
async def build(tmp_path: Path, fresh_process: None) -> AsyncIterator[Build]:
    Seen.jobs, Seen.follow_ups = [], []
    define()
    templates = Path.cwd() / "templates"
    templates.mkdir(exist_ok=True)
    (templates / "ua.txt").write_text("{{ result.agent }}")

    @asynccontextmanager
    async def make(*, serve: bool = True) -> AsyncIterator[tuple[Bast, httpx.AsyncClient | None]]:
        url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/user_agent.db"
        settings = Settings(
            database_url=url, app_key=SECRET, realtime_broker="memory", queue_driver="memory"
        )
        app = Bast(features=FEATURES, settings=settings)
        async with app.database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        transport = httpx.ASGITransport(app=app)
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


def agent(value: str) -> dict[str, str]:
    return {"User-Agent": value}


async def rest(client: httpx.AsyncClient, headers: dict[str, str], path: str = "/api/ua/whoami") -> Any:
    response = await client.post(path, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["agent"]


DOORS = ("rest", "graphql", "mcp", "realtime", "page")


async def through(door: str, app: Bast, client: httpx.AsyncClient, headers: dict[str, str]) -> Any:
    if door == "rest":
        return await rest(client, headers)
    if door == "graphql":
        response = await client.post("/graphql", json={"query": "{ uaWhoami }"}, headers=headers)
        assert response.status_code == 200, response.text
        assert "errors" not in response.json(), response.text
        return response.json()["data"]["uaWhoami"]["agent"]
    if door == "mcp":
        async with mcp_client(app, headers) as tools:
            return body(await tools.call_tool("ua_whoami", {}))["agent"]
    if door == "realtime":
        async with connect_realtime(app, "/realtime", headers=headers) as socket:
            assert (await socket.auth())["type"] == "ready"
            answer = await socket.call("ua_whoami")
        assert answer["type"] == "result", answer
        return answer["data"]["agent"]
    response = await client.get("/ua/page", headers=headers)
    assert response.status_code == 200, response.text
    return response.text


@pytest.mark.parametrize("door", DOORS)
async def test_user_agent_reaches_action_on_every_door(build: Build, door: str) -> None:
    async with build() as (app, client):
        assert await through(door, app, client, agent(AGENT)) == AGENT


@pytest.mark.parametrize("door", ("rest", "graphql", "mcp", "realtime"))
async def test_user_agent_cut_to_256(build: Build, door: str) -> None:
    long = "a" * (USER_AGENT_LENGTH + 50)
    async with build() as (app, client):
        assert await through(door, app, client, agent(long)) == "a" * USER_AGENT_LENGTH


async def test_empty_user_agent_is_none(build: Build) -> None:
    async with build() as (_, client):
        assert await rest(client, agent("")) is None


async def test_missing_user_agent_is_none(build: Build) -> None:
    async with build() as (app, _):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            client.headers.pop("User-Agent", None)
            assert await rest(client, {}) is None


async def test_job_has_none(build: Build) -> None:
    async with build() as (_, client):
        assert await rest(client, agent(AGENT), "/api/ua/queue") == AGENT
        assert await run_pending() == 1
    assert Seen.jobs == [None]


async def test_context_block_has_none() -> None:
    async with bast.context(actor=bast.system("t"), org=None) as ctx:
        assert ctx.user_agent is None


async def test_internal_call_has_none(build: Build) -> None:
    async with build(serve=False) as (app, _), TestClient(app) as test_client:
        result = await test_client.call("ua_whoami", via="internal")
    assert result.ok() == {"agent": None}


async def test_child_context_copies_user_agent(database: Database) -> None:
    async with bast.context(actor=bast.system("t"), org=None) as ctx:
        organization = Organization(name="Acme", slug="acme")
        await organization.save()
        ctx.user_agent = AGENT
        async with child_context(ctx, actor=bast.system("child"), organization_id=organization.id) as child:
            assert child.user_agent == AGENT


async def test_follow_up_sees_user_agent(build: Build) -> None:
    async with build() as (_, client):
        response = await client.post("/api/ua/refuse", headers=agent(AGENT))
    assert response.status_code == 401, response.text
    assert Seen.follow_ups == [AGENT]
