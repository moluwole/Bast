"""A `refuse="pass"` limit on every door: the call over it succeeds, the action runs, and the payload carries the
`RATE_LIMITED` user error with its retry-after (coordinator's ruling on G22). REST, GraphQL, MCP and the WebSocket."""

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from pydantic import BaseModel

from bast import Action, Bast, Context, ErrorCodes, Problem, RateLimit, Settings, UserError, user_errors
from bast.testing import TestClient

RAN: list[str] = []
"""The door of each call `rl_send_code` ran for."""


class SendCodePayload(BaseModel):
    sent: bool
    errors: list[UserError]


@pytest.fixture
async def client(settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    RAN.clear()

    class RlSendCode(Action):
        """Send a code, at most once a minute per address; over that, say so in the payload."""

        policy = "public"
        mutates = False
        tool = True
        rate_limits = (RateLimit("1/minute", by="ip", refuse="pass"),)

        async def handle(self, ctx: Context) -> SendCodePayload:
            RAN.append(ctx.via)
            if ctx.rate_limited is not None:
                problem = Problem(
                    ErrorCodes.RATE_LIMITED, "Try again later", retry_after_seconds=ctx.rate_limited.retry_after
                )
                return SendCodePayload(sent=False, errors=user_errors([problem]))
            return SendCodePayload(sent=True, errors=[])

    del RlSendCode
    app = Bast(
        features=("rate_limits", "mcp", "realtime"),
        settings=settings.model_copy(update={"rate_limit_store": "memory"}),
    )
    async with TestClient(app) as running:
        yield running


def _check(payloads: list[dict[str, Any]], retry_key: str) -> None:
    first, second = payloads
    assert first == {"sent": True, "errors": []}
    assert second["sent"] is False
    [error] = second["errors"]
    assert error["code"] == "RATE_LIMITED"
    assert 1 <= error[retry_key] <= 60


async def test_rest(client: TestClient) -> None:
    from bast.testing.doors import rest_routes

    route = rest_routes(client.app)["rl_send_code"]
    responses = [await client.rest.request(route.method, route.path, json={}) for _ in range(2)]
    assert [response.status_code for response in responses] == [200, 200]
    assert "retry-after" not in responses[1].headers
    _check([response.json() for response in responses], "retry_after_seconds")
    assert RAN == ["rest", "rest"]


async def test_graphql(client: TestClient) -> None:
    query = "{ rlSendCode { sent errors { code retryAfterSeconds } } }"
    bodies = [await client.graphql(query) for _ in range(2)]
    assert all("errors" not in body for body in bodies), bodies
    _check([body["data"]["rlSendCode"] for body in bodies], "retryAfterSeconds")
    assert RAN == ["graphql", "graphql"]


async def test_graphql_root_fields_each_get_their_own_result(client: TestClient) -> None:
    # Two root fields are two calls: the first is within the limit, the second over it, in one document.
    body = await client.graphql("{ a: rlSendCode { sent errors { code } } b: rlSendCode { sent errors { code } } }")
    assert "errors" not in body, body
    assert sorted(body["data"][alias]["sent"] for alias in ("a", "b")) == [False, True]
    assert RAN == ["graphql", "graphql"]


async def test_mcp_tool(client: TestClient) -> None:
    from bast.mcp import PATH
    from bast.testing.doors import MCP_HEADERS

    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "rl_send_code", "arguments": {}}}
    answers = [(await client.rest.post(PATH, json=call, headers=MCP_HEADERS)).json() for _ in range(2)]
    results = [answer["result"] for answer in answers]
    assert [result.get("isError", False) for result in results] == [False, False], answers
    _check([result["structuredContent"] for result in results], "retry_after_seconds")
    assert json.loads(results[1]["content"][0]["text"]) == results[1]["structuredContent"]
    assert RAN == ["tool", "tool"]


async def test_websocket(client: TestClient) -> None:
    answers: list[dict[str, Any]] = []
    async with client.websocket() as socket:
        for number in (1, 2):
            await socket.send_text(json.dumps({"type": "call", "id": f"w{number}", "action": "rl_send_code", "input": {}}))
            answers.append(await socket._answer(f"w{number}"))  # pyright: ignore[reportPrivateUsage]
    assert [answer["type"] for answer in answers] == ["result", "result"], answers
    _check([answer["data"] for answer in answers], "retry_after_seconds")
    assert RAN == ["websocket", "websocket"]
