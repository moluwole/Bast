"""Rate limits end to end: the `rate_limits` feature installs the limiter as feature action middleware, so
the REST, GraphQL and MCP tool doors refuse a caller over a limit before the action runs, and jobs (which no
action middleware wraps) are never limited."""

import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from bast import Action, ActionCall, Bast, Context, RateLimit, Settings
from bast import actions as bast_actions
from bast._context import context
from bast.audit import AuditEntry
from bast.database import engine as bast_db
from bast.hooks import get_hooks
from bast.middleware import CallNext
from bast.models import registry
from bast.pipeline import run_action
from bast.rate_limits.store import Decision, Hit, MemoryStore, StoreUnavailable
from tests.conftest import ALL_FEATURES
from tests.support.mcp import body, error, mcp_client, running
from tests.support.mcp_tokens import MINISHOP, define_tools, make_token, make_world
from tests.support.rate_limits import EMAIL, PROXY, SYSTEM, WRONG, Served, define_ping, make_user

# --- REST: login ------------------------------------------------------------------------------------


async def test_login_brute_force_by_email(serve: Served) -> None:
    client = await serve()
    await make_user()
    codes = [(await client.post("/api/auth/login", json=WRONG)).status_code for _ in range(5)]
    assert codes == [401] * 5
    refused = await client.post("/api/auth/login", json=WRONG)
    assert refused.status_code == 429, refused.text
    assert refused.json()["error"]["code"] == "rate_limited"
    assert int(refused.headers["Retry-After"]) >= 1
    other = await client.post("/api/auth/login", json={**WRONG, "email": "bo@x.io"})
    assert other.status_code == 401, other.text


async def test_feature_off_no_limit(serve: Served) -> None:
    client = await serve(features=("database", "auth", "audit"))
    await make_user()
    assert get_hooks().action_middleware == ()
    codes = [(await client.post("/api/auth/login", json=WRONG)).status_code for _ in range(8)]
    assert codes == [401] * 8


async def test_refusal_audited_once(serve: Served) -> None:
    client = await serve()
    await make_user()
    codes = [(await client.post("/api/auth/login", json=WRONG)).status_code for _ in range(9)]
    assert codes == [401] * 5 + [429] * 4
    async with context(actor=SYSTEM, org=None):
        found = await AuditEntry.where(action="login", error="RateLimited").get()
    assert [(entry.outcome, entry.via) for entry in found] == [("denied", "rest")]


async def test_read_refusal_not_audited(serve: Served) -> None:
    define_ping()  # mutates = False, no audit_reads
    client = await serve()
    assert [(await client.post("/api/rl/ping")).status_code for _ in range(3)] == [200, 200, 429]
    async with context(actor=SYSTEM, org=None):
        assert await AuditEntry.where(action="rl_ping").get() == []


async def test_app_middleware_runs_inside_the_limiter(serve: Served) -> None:
    define_ping()
    seen: list[str] = []

    async def record(call: ActionCall, call_next: CallNext) -> Any:
        seen.append(call.action)
        return await call_next()

    client = await serve(action_middleware=(record,))
    assert [(await client.post("/api/rl/ping")).status_code for _ in range(3)] == [200, 200, 429]
    assert seen == ["rl_ping", "rl_ping"]  # the refused call never reached the app's middleware


# --- GraphQL: each root field is one call -----------------------------------------------------------


async def test_graphql_batching_counts_each_field(serve: Served) -> None:
    client = await serve()
    await make_user()
    fields = " ".join(f'f{i}: login(email: "{EMAIL}", password: "{WRONG["password"]}") {{ accessToken }}' for i in range(20))
    response = await client.post("/graphql", json={"query": f"mutation {{ {fields} }}"})
    assert response.status_code == 200, response.text
    by_field = {error["path"][0]: error["extensions"]["code"] for error in response.json()["errors"]}
    assert by_field == {f"f{i}": "unauthenticated" if i < 5 else "rate_limited" for i in range(20)}
    assert int(response.headers["Retry-After"]) >= 1


# --- addresses behind a trusted proxy ---------------------------------------------------------------


async def test_trusted_proxy_end_to_end(serve: Served) -> None:
    define_ping()
    client = await serve(trusted_proxies=PROXY)

    async def ping(address: str) -> int:
        return (await client.post("/api/rl/ping", headers={"X-Forwarded-For": address})).status_code

    assert [await ping("198.51.100.1") for _ in range(3)] == [200, 200, 429]
    assert [await ping("198.51.100.2") for _ in range(2)] == [200, 200]


# --- jobs are not limited -----------------------------------------------------------------------------


async def test_job_not_limited(serve: Served) -> None:
    define_ping()
    client = await serve()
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
    serve: Served, store_down: None, caplog: pytest.LogCaptureFixture
) -> None:
    client = await serve()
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
    serve: Served, store_down: None, caplog: pytest.LogCaptureFixture
) -> None:
    client = await serve()
    await make_user()
    query = f'mutation {{ login(email: "{EMAIL}", password: "{WRONG["password"]}") {{ accessToken }} }}'
    with caplog.at_level(logging.WARNING):
        response = await client.post("/graphql", json={"query": query})
    assert response.status_code == 200, response.text
    [error] = response.json()["errors"]
    assert error["extensions"] == {"code": "busy", "retryAfter": 1}
    assert response.headers["Retry-After"] == "1"
    assert not database_busy_logged(caplog)


async def test_store_down_fails_open_through_rest(serve: Served, store_down: None) -> None:
    define_ping()  # no `fail`, and the app default is open
    client = await serve()
    assert [(await client.post("/api/rl/ping")).status_code for _ in range(3)] == [200, 200, 200]


# --- the Redis store, wired by the feature ------------------------------------------------------------


async def test_login_brute_force_by_email_in_redis(
    serve: Served, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import redis.asyncio as aioredis

    from bast.rate_limits import redis_store
    from bast.rate_limits.redis_store import RedisStore

    class PatientStore(RedisStore):
        """The app's store with a generous timeout: its production 0.5 s fails fast on a request path, but a full
        garbage collection or a busy CI runner stalling the event loop would fail this test about something else
        (see `tests/rate_limits/test_redis_store.py`'s `store`)."""

        def __init__(self, url: str, **options: Any) -> None:
            super().__init__(url, **{"timeout": 5.0, **options})

    monkeypatch.setattr(redis_store, "RedisStore", PatientStore)  # the feature imports it when it installs
    raw = aioredis.from_url(redis_url)

    async def keys(pattern: str) -> list[bytes]:
        return [key async for key in raw.scan_iter(match=pattern)]

    async def forget() -> None:
        for key in await keys("bast:rl:*"):  # the store's own, fixed prefix (one Redis db per test worker)
            await raw.delete(key)

    await forget()
    try:
        client = await serve(rate_limit_store="redis", redis_url=redis_url)
        await make_user()
        codes = [(await client.post("/api/auth/login", json=WRONG)).status_code for _ in range(8)]
        assert codes == [401] * 5 + [429] * 3
        assert len(await keys("bast:rl:audit:*")) == 1  # three refusals, one audit marker
        async with context(actor=SYSTEM, org=None):
            assert len(await AuditEntry.where(action="login", error="RateLimited").get()) == 1

        limiter = get_hooks().rate_limiter
        assert limiter is not None
        store = limiter._config.store  # pyright: ignore[reportPrivateUsage]
        assert isinstance(store, PatientStore)
        pool = store._redis.connection_pool  # pyright: ignore[reportPrivateUsage]
        assert pool.connection_kwargs["socket_timeout"] == 5.0  # the generous timeout took
        assert any(connection.is_connected for connection in pool._available_connections)  # pyright: ignore[reportPrivateUsage]
        async with running(serve.apps[-1]):
            pass  # startup, then shutdown: the feature's shutdown hook closes the store
        assert not any(connection.is_connected for connection in pool._available_connections)  # pyright: ignore[reportPrivateUsage]
    finally:
        await forget()
        await raw.aclose()


# --- config/rate_limits.py, through a door ------------------------------------------------------------


def define_open() -> None:
    """`rl_open` (POST /api/rl/open), public, with no limits of its own: the app default applies."""

    class RlOpen(Action):
        """Answer."""

        policy = "public"
        mutates = False
        path = "/rl/open"

        async def handle(self, ctx: Context) -> dict[str, bool]:
            return {"ok": True}

    del RlOpen


async def test_config_file_override_removal_and_default(
    serve: Served, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "rlcfg_e2e"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "rate_limits.py").write_text(
        "from bast import RateLimit\n"
        "default = (RateLimit('1/minute', by='ip'),)\n"
        "limits = {\n"
        "    'login': (RateLimit('2/minute', by='ip', fail='closed'),),\n"  # replaces the built-in pair
        "    'refresh': (),\n"  # removes the built-in limit
        "}\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    define_open()
    client = await serve(config_package="rlcfg_e2e")
    await make_user()

    # The override: two a minute per address, whatever the email (the built-in allowed five per email).
    logins = [{**WRONG, "email": f"u{i}@x.io"} for i in range(3)]
    assert [(await client.post("/api/auth/login", json=body)).status_code for body in logins] == [401, 401, 429]
    # `()`: refresh is not limited at all (its built-in limit is 30 a minute).
    refreshes = [(await client.post("/api/auth/refresh", json={"refresh_token": "x"})).status_code for _ in range(35)]
    assert 429 not in refreshes
    # `default`: an action with no limits of its own gets it.
    assert [(await client.post("/api/rl/open")).status_code for _ in range(2)] == [200, 429]


# --- scope: one counter several actions share (17tnw2bv7wf) ---------------------------------------------------


def define_onboarding() -> None:
    """`rl_update_step` and `rl_complete`, public: 3 calls per address per minute across both (scope `onboarding`)."""
    shared = (RateLimit("3/minute", by="ip", scope="onboarding"),)

    class RlUpdateStep(Action):
        """Record an onboarding step."""

        policy = "public"
        path = "/rl/step"
        rate_limits = shared

        async def handle(self, ctx: Context) -> dict[str, bool]:
            return {"ok": True}

    class RlComplete(Action):
        """Finish onboarding."""

        policy = "public"
        path = "/rl/complete"
        rate_limits = shared

        async def handle(self, ctx: Context) -> dict[str, bool]:
            return {"ok": True}

    del RlUpdateStep, RlComplete


async def test_a_scope_is_one_budget_across_actions_and_doors(serve: Served) -> None:
    define_onboarding()
    client = await serve()
    assert (await client.post("/api/rl/step")).status_code == 200
    assert (await client.post("/api/rl/complete")).status_code == 200
    graphql = await client.post("/graphql", json={"query": "mutation { rlUpdateStep }"})
    assert graphql.json().get("errors") is None, graphql.text
    refused = await client.post("/api/rl/complete")
    assert refused.status_code == 429, refused.text
    assert (await client.post("/api/rl/step")).status_code == 429


async def test_graphql_batching_counts_each_scoped_field(serve: Served) -> None:
    define_onboarding()
    client = await serve()
    query = "mutation { a: rlUpdateStep b: rlComplete c: rlUpdateStep d: rlComplete }"
    response = await client.post("/graphql", json={"query": query})
    assert response.status_code == 200, response.text
    by_field = {error["path"][0]: error["extensions"]["code"] for error in response.json()["errors"]}
    assert by_field == {"d": "rate_limited"}  # three calls in all, across the two actions
