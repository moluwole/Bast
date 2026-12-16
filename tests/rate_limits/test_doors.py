"""Rate limits as a client sees them through each door: every built-in limit at its threshold, the values
that must share a counter, a bad credential, and the MCP tool door's refusal."""

import logging
import os
import sys
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from bast import Action, Bast, Context, RateLimit, Settings
from bast._context import ANONYMOUS
from bast.database import engine as bast_db
from bast.errors import RateLimited
from bast.models import registry
from bast.rate_limits.limiter import CallInfo, Limiter
from bast.rate_limits.store import Decision, Hit, MemoryStore, StoreUnavailable
from bast.rate_limits.table import BUILT_IN, LimiterConfig
from tests.conftest import ALL_FEATURES
from tests.support.mcp import body, error, mcp_client, running
from tests.support.mcp_tokens import MINISHOP, World, define_tools, make_token, make_world
from tests.support.rate_limits import EMAIL, FEATURES, PROXY, Served, define_ping, make_user

MAIL = ("mail",)


async def statuses(client: Any, path: str, bodies: list[dict[str, Any]], **options: Any) -> list[int]:
    return [(await client.post(path, json=json, **options)).status_code for json in bodies]


# --- every built-in limit refuses at its threshold, and not before -----------------------------------


@pytest.mark.parametrize(
    ("features", "path", "count", "body"),
    [
        ((), "/api/auth/refresh", 30, lambda i: {"refresh_token": f"not-a-token-{i}"}),
        ((), "/api/auth/register", 10, lambda i: {"email": f"u{i}@x.io", "password": "pw", "name": "U"}),
        (
            ("organizations",),
            "/api/auth/register",
            10,
            lambda i: {"email": f"u{i}@x.io", "password": "pw", "name": "U", "organization_name": "O"},
        ),
        (MAIL, "/api/auth/password-reset/request", 3, lambda i: {"email": EMAIL}),  # by email
        (MAIL, "/api/auth/password-reset/request", 5, lambda i: {"email": f"u{i}@x.io"}),  # by address
        (MAIL, "/api/auth/password-reset/confirm", 10, lambda i: {"token": f"t{i}", "password": "pw"}),
    ],
    ids=["refresh", "register", "register-with-organizations", "reset-request-by-email", "reset-request-by-ip", "reset"],
)
async def test_built_in_limit_refuses_at_its_threshold(
    serve: Served, features: tuple[str, ...], path: str, count: int, body: Any
) -> None:
    client = await serve(features=(*FEATURES, *features))
    codes = await statuses(client, path, [body(i) for i in range(count + 1)])
    assert 429 not in codes[:count], codes
    assert codes[count] == 429


async def test_email_case_and_space_variants_share_a_counter(serve: Served) -> None:
    client = await serve(trusted_proxies=PROXY)
    await make_user()
    spellings = ["ada@x.io", "Ada@X.io", " ADA@x.io", "ada@X.IO ", "Ada@x.io"]
    for index, email in enumerate(spellings):  # each from its own address: only the email limit is shared
        headers = {"X-Forwarded-For": f"198.51.100.{index + 1}"}
        response = await client.post("/api/auth/login", json={"email": email, "password": "wrong"}, headers=headers)
        assert response.status_code == 401, response.text
    refused = await client.post(
        "/api/auth/login", json={"email": "ADA@X.IO", "password": "wrong"}, headers={"X-Forwarded-For": "198.51.100.9"}
    )
    assert refused.status_code == 429


async def test_ipv6_addresses_in_one_slash_64_share_a_counter(serve: Served) -> None:
    define_ping()
    client = await serve(trusted_proxies=PROXY)

    async def ping(address: str) -> int:
        return (await client.post("/api/rl/ping", headers={"X-Forwarded-For": address})).status_code

    assert [await ping("2001:db8:1:2::1"), await ping("2001:db8:1:2:ffff::9")] == [200, 200]
    assert await ping("2001:db8:1:2:abcd:1:2:3") == 429  # the same /64
    assert await ping("2001:db8:1:3::1") == 200  # the next /64 counts apart


async def test_email_refusal_does_not_consume_the_ip_limit() -> None:
    # The real login limits: 20/minute per address, 10/hour (burst 5) per email; a refused call charges neither.
    limiter = Limiter(LimiterConfig({"login": BUILT_IN["login"]}, MemoryStore(clock=lambda: 1000.0), "open", None))

    def login(email: str) -> CallInfo:
        return CallInfo("login", "rest", ANONYMOUS, None, {}, "198.51.100.1", "198.51.100.1", {"email": email}, True)

    for _ in range(5):
        await limiter.check(login(EMAIL))
    for _ in range(3):  # refused by the email limit
        with pytest.raises(RateLimited):
            await limiter.check(login(EMAIL))
    for index in range(15):  # the address still has 20 - 5 = 15
        await limiter.check(login(f"u{index}@x.io"))
    with pytest.raises(RateLimited):
        await limiter.check(login("fresh@x.io"))


# --- a bad credential ---------------------------------------------------------------------------------


async def test_bad_credential_is_refused_and_not_counted(serve: Served) -> None:
    define_ping(RateLimit("2/minute", by="ip"))
    client = await serve()
    bad = [{"Authorization": "Bearer not-a-real-token"}, {"X-Api-Key": "not-a-real-key"}] * 3
    for headers in bad:
        response = await client.post("/api/rl/ping", headers=headers)
        assert response.status_code == 401, response.text
    # The six refusals spent nothing: the address still has its whole allowance.
    assert [(await client.post("/api/rl/ping")).status_code for _ in range(3)] == [200, 200, 429]


# --- the MCP tool door --------------------------------------------------------------------------------


@pytest.fixture
async def tool_app(tmp_path: Path, settings: Settings) -> AsyncIterator[Any]:
    """`await tool_app(*limits)`: the minishop app with the `mcp` and `rate_limits` features, a tool `rl_tool`
    limited by `limits`, and its world (Ada, signed in by personal MCP tokens)."""
    engines: list[Any] = []

    async def make(*limits: RateLimit) -> tuple[Bast, World]:
        sys.modules.pop(MINISHOP, None)
        define_tools()

        class RlTool(Action):
            """A limited tool."""

            policy = "token_tests.user"
            mutates = False
            tool = True
            path = "/rl/tool"
            rate_limits = limits

            async def handle(self, ctx: Context) -> dict[str, bool]:
                return {"ok": True}

        del RlTool
        url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/rate_limits_tool.db"
        app = Bast(
            modules=[MINISHOP],
            features=(*ALL_FEATURES, "mcp", "rate_limits"),
            settings=settings.model_copy(update={"database_url": url, "rate_limit_store": "memory"}),
        )
        engines.append(app.database.engine)
        async with app.database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        return app, await make_world()

    try:
        yield make
    finally:
        for engine in engines:
            async with engine.begin() as conn:
                await conn.run_sync(registry.metadata.drop_all)
            await engine.dispose()
        bast_db.reset()


async def test_tool_refusal_carries_retry_after(tool_app: Any) -> None:
    app, world = await tool_app(RateLimit("1/minute", by="credential"))
    token = await make_token(world.ada, world.org_a, name="laptop")
    async with running(app), mcp_client(app, {"Authorization": f"Bearer {token}"}) as client:
        first = await client.call_tool("rl_tool", {})
        second = await client.call_tool("rl_tool", {})
    assert body(first) == {"ok": True}
    refused = error(second)
    assert refused["code"] == "rate_limited"
    assert 1 <= refused["details"]["retry_after"] <= 60


async def test_tool_caller_limit_shares_one_counter_across_a_users_tokens(tool_app: Any) -> None:
    app, world = await tool_app(RateLimit("2/minute", by="caller"))
    laptop = await make_token(world.ada, world.org_a, name="laptop")
    desktop = await make_token(world.ada, world.org_a, name="desktop")
    async with running(app):
        async with mcp_client(app, {"Authorization": f"Bearer {laptop}"}) as client:
            results = [await client.call_tool("rl_tool", {}) for _ in range(2)]
        async with mcp_client(app, {"Authorization": f"Bearer {desktop}"}) as client:
            other = await client.call_tool("rl_tool", {})
    assert [body(result) for result in results] == [{"ok": True}] * 2
    assert error(other)["code"] == "rate_limited"  # the second token is the same user: one counter


async def test_tool_store_outage_is_busy_not_a_database_lock_wait(
    tool_app: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def down(self: MemoryStore, hits: Sequence[Hit]) -> Decision:
        raise StoreUnavailable("connection refused")

    monkeypatch.setattr(MemoryStore, "hit", down)
    app, world = await tool_app(RateLimit("5/minute", by="caller", fail="closed"))
    token = await make_token(world.ada, world.org_a, name="laptop")
    with caplog.at_level(logging.WARNING):
        async with running(app), mcp_client(app, {"Authorization": f"Bearer {token}"}) as client:
            result = await client.call_tool("rl_tool", {})
    assert error(result) == {
        "code": "busy",
        "message": "Rate limiting is unavailable; try again in a moment",
        "details": {"retry_after": 1},
    }
    assert not any("database was busy" in record.getMessage() for record in caplog.records)
