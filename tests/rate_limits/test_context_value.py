"""`ctx.rate_limited`: set for the one action a door ran over a `refuse="pass"` limit, and for no other call. Not a
call that action runs from `handle`, not a call an app middleware runs before it, and not an internal or job call.
The outer action still reads its own after a nested call returns (coordinator, design approval)."""

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest

from bast import Action, ActionCall, Bast, Context, RateLimit, RateLimitResult, Settings, run_action
from bast._context import system
from bast.actions import registry
from bast.testing import TestClient

SEEN: dict[str, list[RateLimitResult | None]] = {}
SYSTEM = system("test")


def _seen(name: str, ctx: Context) -> None:
    SEEN.setdefault(name, []).append(ctx.rate_limited)


async def inner_call(via: Any = "internal") -> None:
    await run_action(registry["rl_inner"], {}, actor=SYSTEM, organization_id=None, via=via)


async def runs_inner_first(call: ActionCall, call_next: Callable[[], Awaitable[Any]]) -> Any:
    """An app middleware (inside the limiter) that runs an action of its own before the call."""
    if call.action == "rl_outer":
        await inner_call()
    return await call_next()


@pytest.fixture
async def client(settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    SEEN.clear()

    class RlInner(Action):
        """Record what it sees."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context) -> dict[str, bool]:
            _seen("inner", ctx)
            return {"ok": True}

    class RlOuter(Action):
        """Over its limit, still run: record what it sees before and after a nested call."""

        policy = "public"
        mutates = False
        rate_limits = (RateLimit("1/minute", by="ip", refuse="pass"),)

        async def handle(self, ctx: Context) -> dict[str, bool]:
            _seen("outer", ctx)
            await inner_call()
            _seen("outer after", ctx)
            return {"ok": True}

    del RlInner, RlOuter
    app = Bast(
        features=("rate_limits",),
        settings=settings.model_copy(update={"rate_limit_store": "memory"}),
        action_middleware=[runs_inner_first],
    )
    async with TestClient(app) as running:
        yield running


async def _post_outer(client: TestClient) -> None:
    from bast.testing.doors import rest_routes

    route = rest_routes(client.app)["rl_outer"]
    response = await client.rest.request(route.method, route.path, json={})
    assert response.status_code == 200, response.text


async def test_set_for_the_call_over_the_limit_only(client: TestClient) -> None:
    await _post_outer(client)
    await _post_outer(client)
    first, second = SEEN["outer"]
    assert first is None
    assert second is not None and 1 <= second.retry_after <= 60
    assert second.limit == RateLimit("1/minute", by="ip", refuse="pass")


async def test_the_outer_action_keeps_its_own_after_a_nested_call(client: TestClient) -> None:
    await _post_outer(client)
    await _post_outer(client)
    assert SEEN["outer after"] == SEEN["outer"]
    assert SEEN["outer after"][1] is not None


async def test_nested_and_middleware_calls_see_none(client: TestClient) -> None:
    await _post_outer(client)
    await _post_outer(client)
    # Per door call: the middleware's call, then the nested one from `handle`; none of them was limited.
    assert SEEN["inner"] == [None, None, None, None]


@pytest.mark.parametrize("via", ["internal", "job"])
async def test_internal_and_job_calls_see_none(client: TestClient, via: str) -> None:
    await _post_outer(client)
    SEEN.clear()
    await inner_call(via)
    assert SEEN == {"inner": [None]}
