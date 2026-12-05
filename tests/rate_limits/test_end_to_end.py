"""Rate limits end to end: the `rate_limits` feature installs the limiter as feature action middleware, so
the REST, GraphQL and MCP tool doors refuse a caller over a limit before the action runs, and jobs (which no
action middleware wraps) are never limited."""

import logging
import os
import sys
from collections.abc import Sequence
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast import Action, ActionCall, Bast, Context, RateLimit, Settings
from bast import actions as bast_actions
from bast._context import context, system
from bast.audit import AuditEntry
from bast.auth import User, hash_password
from bast.database import engine as bast_db
from bast.hooks import get_hooks
from bast.middleware import CallNext
from bast.models import registry
from bast.pipeline import run_action
from bast.rate_limits.store import Decision, Hit, MemoryStore, StoreUnavailable
from tests.conftest import ALL_FEATURES
from tests.support.mcp import body, error, mcp_client, running
from tests.support.mcp_tokens import MINISHOP, define_tools, make_token, make_world

SYSTEM = system("test")
SECRET = SecretStr("rate-limits-end-to-end-secret-key-32-bytes")
FEATURES = ("database", "auth", "audit", "rate_limits")
EMAIL = "ada@x.io"
WRONG = {"email": EMAIL, "password": "not the right password"}
PROXY = "127.0.0.1"


@pytest.fixture
async def serve(tmp_path: Path, fresh_process: None) -> AsyncIterator[Any]:
    """`await serve(features=..., action_middleware=..., **settings)`: an app (no modules: Bast's own
    actions and any the test defined) with its tables made, the memory store, and a client whose
    transport reports address `PROXY`. Tables dropped and clients closed afterwards."""
    apps: list[Bast] = []
    clients: list[httpx.AsyncClient] = []

    async def make(
        features: tuple[str, ...] = FEATURES, action_middleware: tuple[object, ...] = (), **settings: Any
    ) -> httpx.AsyncClient:
        url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/rate_limits_e2e.db"
        app = Bast(
            features=features,
            settings=Settings(database_url=url, app_key=SECRET, rate_limit_store="memory", **settings),
            action_middleware=action_middleware,
        )
        async with app.database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        apps.append(app)
        transport = httpx.ASGITransport(app=app, client=(PROXY, 50000))
        client = httpx.AsyncClient(transport=transport, base_url="http://test")
        clients.append(client)
        return client

    try:
        yield make
    finally:
        for client in clients:
            await client.aclose()
        for app in apps:
            async with app.database.engine.begin() as conn:
                await conn.run_sync(registry.metadata.drop_all)
            await app.database.engine.dispose()
        bast_db.reset()


async def make_user(email: str = EMAIL) -> None:
    async with context(actor=SYSTEM, org=None):
        await User(email=email, password_hash=hash_password("correct horse battery"), name="Ada").save()


def define_ping() -> None:
    """`rl_ping` (POST /api/rl/ping), public, two calls a minute per address."""

    class RlPing(Action):
        """Answer, at most twice a minute per address."""

        policy = "public"
        mutates = False
        path = "/rl/ping"
        rate_limits = (RateLimit("2/minute", by="ip"),)

        async def handle(self, ctx: Context) -> dict[str, bool]:
            return {"ok": True}

    del RlPing


# --- REST: login ------------------------------------------------------------------------------------


async def test_login_brute_force_by_email(serve: Any) -> None:
    client: httpx.AsyncClient = await serve()
    await make_user()
    codes = [(await client.post("/api/auth/login", json=WRONG)).status_code for _ in range(5)]
    assert codes == [401] * 5
    refused = await client.post("/api/auth/login", json=WRONG)
    assert refused.status_code == 429, refused.text
    assert refused.json()["error"]["code"] == "rate_limited"
    assert int(refused.headers["Retry-After"]) >= 1
    other = await client.post("/api/auth/login", json={**WRONG, "email": "bo@x.io"})
    assert other.status_code == 401, other.text


async def test_feature_off_no_limit(serve: Any) -> None:
    client: httpx.AsyncClient = await serve(features=("database", "auth", "audit"))
    await make_user()
    assert get_hooks().action_middleware == ()
    codes = [(await client.post("/api/auth/login", json=WRONG)).status_code for _ in range(8)]
    assert codes == [401] * 8


async def test_refusal_audited_once(serve: Any) -> None:
    client: httpx.AsyncClient = await serve()
    await make_user()
    codes = [(await client.post("/api/auth/login", json=WRONG)).status_code for _ in range(9)]
    assert codes == [401] * 5 + [429] * 4
    async with context(actor=SYSTEM, org=None):
        found = await AuditEntry.where(action="login", error="RateLimited").get()
    assert [(entry.outcome, entry.via) for entry in found] == [("denied", "rest")]


async def test_read_refusal_not_audited(serve: Any) -> None:
    define_ping()  # mutates = False, no audit_reads
    client: httpx.AsyncClient = await serve()
    assert [(await client.post("/api/rl/ping")).status_code for _ in range(3)] == [200, 200, 429]
    async with context(actor=SYSTEM, org=None):
        assert await AuditEntry.where(action="rl_ping").get() == []


async def test_app_middleware_runs_inside_the_limiter(serve: Any) -> None:
    define_ping()
    seen: list[str] = []

    async def record(call: ActionCall, call_next: CallNext) -> Any:
        seen.append(call.action)
        return await call_next()

    client: httpx.AsyncClient = await serve(action_middleware=(record,))
    assert [(await client.post("/api/rl/ping")).status_code for _ in range(3)] == [200, 200, 429]
    assert seen == ["rl_ping", "rl_ping"]  # the refused call never reached the app's middleware


# --- GraphQL: each root field is one call -----------------------------------------------------------


async def test_graphql_batching_counts_each_field(serve: Any) -> None:
    client: httpx.AsyncClient = await serve()
    await make_user()
    fields = " ".join(f'f{i}: login(email: "{EMAIL}", password: "{WRONG["password"]}")' for i in range(20))
    response = await client.post("/graphql", json={"query": f"mutation {{ {fields} }}"})
    assert response.status_code == 200, response.text
    by_field = {error["path"][0]: error["extensions"]["code"] for error in response.json()["errors"]}
    assert by_field == {f"f{i}": "unauthenticated" if i < 5 else "rate_limited" for i in range(20)}
    assert int(response.headers["Retry-After"]) >= 1


# --- addresses behind a trusted proxy ---------------------------------------------------------------


async def test_trusted_proxy_end_to_end(serve: Any) -> None:
    define_ping()
    client: httpx.AsyncClient = await serve(trusted_proxies=PROXY)

    async def ping(address: str) -> int:
        return (await client.post("/api/rl/ping", headers={"X-Forwarded-For": address})).status_code

    assert [await ping("198.51.100.1") for _ in range(3)] == [200, 200, 429]
    assert [await ping("198.51.100.2") for _ in range(2)] == [200, 200]


# --- jobs are not limited -----------------------------------------------------------------------------


async def test_job_not_limited(serve: Any) -> None:
    define_ping()
    client: httpx.AsyncClient = await serve()
    assert [(await client.post("/api/rl/ping")).status_code for _ in range(3)] == [200, 200, 429]
    spec = bast_actions.registry["rl_ping"]
    for _ in range(3):  # as the job runner runs a job: `run_action` via "job", no door, no middleware
        assert await run_action(spec, {}, actor=SYSTEM, organization_id=None, via="job") == {"ok": True}


# --- the MCP tool door, per personal token ------------------------------------------------------------


async def test_tool_door_limited_per_mcp_token(tmp_path: Path, settings: Settings) -> None:
    sys.modules.pop(MINISHOP, None)
    define_tools()

    class RlTool(Action):
        """A tool limited per credential."""

        policy = "token_tests.user"
        mutates = False
        tool = True
        path = "/rl/tool"
        rate_limits = (RateLimit("2/minute", by="credential"),)

        async def handle(self, ctx: Context) -> dict[str, bool]:
            return {"ok": True}

    del RlTool
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/rate_limits_tool.db"
    app = Bast(
        modules=[MINISHOP],
        features=(*ALL_FEATURES, "mcp", "rate_limits"),
        settings=settings.model_copy(update={"database_url": url, "rate_limit_store": "memory"}),
    )
    engine = app.database.engine
    async with engine.begin() as conn:
        await conn.run_sync(registry.metadata.create_all)
    try:
        world = await make_world()
        first = await make_token(world.ada, world.org_a, name="laptop")
        second = await make_token(world.ada, world.org_a, name="desktop")
        async with running(app):
            async with mcp_client(app, {"Authorization": f"Bearer {first}"}) as client:
                results = [await client.call_tool("rl_tool", {}) for _ in range(3)]
            assert [body(result) for result in results[:2]] == [{"ok": True}] * 2
            assert error(results[2])["code"] == "rate_limited"
            async with mcp_client(app, {"Authorization": f"Bearer {second}"}) as client:
                other = await client.call_tool("rl_tool", {})
            assert body(other) == {"ok": True}
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


# --- a store outage -----------------------------------------------------------------------------------


@pytest.fixture
def store_down(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every memory store answers as an unreachable Redis would."""

    async def hit(self: MemoryStore, hits: Sequence[Hit]) -> Decision:
        raise StoreUnavailable("connection refused")

    monkeypatch.setattr(MemoryStore, "hit", hit)


def database_busy_logged(caplog: pytest.LogCaptureFixture) -> bool:
    return any("database was busy" in record.getMessage() for record in caplog.records)


async def test_store_down_fails_closed_through_rest(
    serve: Any, store_down: None, caplog: pytest.LogCaptureFixture
) -> None:
    client: httpx.AsyncClient = await serve()
    await make_user()
    with caplog.at_level(logging.WARNING):
        response = await client.post("/api/auth/login", json=WRONG)
    assert response.status_code == 503, response.text
    assert response.json()["error"] == {
        "code": "busy",
        "message": "Rate limiting is unavailable; try again in a moment",
        "details": None,
    }
    assert response.headers["Retry-After"] == "1"
    assert not database_busy_logged(caplog)
    assert any("Rate-limit store unavailable" in record.getMessage() for record in caplog.records)


async def test_store_down_fails_closed_through_graphql(
    serve: Any, store_down: None, caplog: pytest.LogCaptureFixture
) -> None:
    client: httpx.AsyncClient = await serve()
    await make_user()
    query = f'mutation {{ login(email: "{EMAIL}", password: "{WRONG["password"]}") }}'
    with caplog.at_level(logging.WARNING):
        response = await client.post("/graphql", json={"query": query})
    assert response.status_code == 200, response.text
    [error] = response.json()["errors"]
    assert error["extensions"] == {"code": "busy", "retryAfter": 1}
    assert response.headers["Retry-After"] == "1"
    assert not database_busy_logged(caplog)


async def test_store_down_fails_open_through_rest(serve: Any, store_down: None) -> None:
    define_ping()  # no `fail`, and the app default is open
    client: httpx.AsyncClient = await serve()
    assert [(await client.post("/api/rl/ping")).status_code for _ in range(3)] == [200, 200, 200]
