"""A JSON number `Decimal` cannot hold (an exponent past its range, `1e-99999999999999999999`) is invalid input on
every door, as it was before the exact read kept each number's text (review round 5, Shadow M1): REST answers 422,
MCP a tool error, GraphQL an invalid-input error, the WebSocket an error answering the call with the connection
left open; never a server error, and the answer repeats no value. One past a float's range (`1e99999999999999999999`)
is refused before the read, as before."""

import json
import logging
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest

from bast import Action, Bast, Context, Settings
from bast.testing import TestClient

TINY = "1e-99999999999999999999"
HUGE = "1e99999999999999999999"
DIGITS = "99999999999999999999"
BODIES = [
    pytest.param('{"amount": ' + TINY + "}", id="a-field"),
    pytest.param('{"amount": 1, "values": [0.5, ' + TINY + ", 2.5]}", id="list-fast-path"),
    pytest.param('{"amount": 1, "named": {"a": 0.5, "b": ' + TINY + "}}", id="dict-values"),
    pytest.param('{"amount": ' + HUGE + "}", id="past-a-float"),
    pytest.param('{"amount": 1, "values": [' + HUGE + "]}", id="list-past-a-float"),
]


@pytest.fixture
async def client(settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    class RxAmounts(Action):
        """Echo the amounts."""

        policy = "public"
        mutates = False
        tool = True

        async def handle(
            self, ctx: Context, amount: Decimal, values: list[Decimal] | None = None, named: dict[str, Decimal] | None = None
        ) -> dict[str, bool]:
            return {"ok": True}

    class RxUnion(Action):
        """Count the values."""

        policy = "public"
        mutates = False
        tool = True

        async def handle(self, ctx: Context, values: list[Decimal | int]) -> int:
            return len(values)

    del RxAmounts, RxUnion
    roomy = settings.model_copy(update={"realtime_max_message_bytes": 1 << 20})
    async with TestClient(Bast(features=("mcp", "realtime"), settings=roomy)) as running:
        yield running


def _no_value(text: str) -> None:
    assert DIGITS not in text, text


@pytest.mark.parametrize("body", BODIES)
async def test_rest_answers_422(client: TestClient, body: str, caplog: pytest.LogCaptureFixture) -> None:
    from bast.testing.doors import rest_routes

    caplog.set_level(logging.DEBUG)
    route = rest_routes(client.app)["rx_amounts"]
    response = await client.rest.request(route.method, route.path, content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 422, response.text
    _no_value(response.text)
    _no_value(caplog.text)


@pytest.mark.parametrize("body", BODIES)
async def test_mcp_answers_a_tool_error(client: TestClient, body: str) -> None:
    from bast.mcp import PATH
    from bast.testing.doors import MCP_HEADERS

    head = '{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "rx_amounts", "arguments": '
    response = await client.rest.post(PATH, content=head + body + "}}", headers=MCP_HEADERS)
    answer: dict[str, Any] = response.json()
    if HUGE in body:  # past a float's range: the envelope's own read refuses it, as before
        assert (response.status_code, answer["error"]["code"]) == (400, -32700), answer
        return
    assert response.status_code == 200, response.text
    result: dict[str, Any] = answer.get("result") or {}
    refused = answer.get("error") is not None or bool(result.get("isError"))
    assert refused, answer
    assert "internal_error" not in response.text, answer
    _no_value(response.text)


@pytest.mark.parametrize("body", BODIES)
async def test_the_websocket_answers_an_error_and_stays_open(client: TestClient, body: str) -> None:
    async with client.websocket() as socket:
        await socket.send_text('{"type": "call", "id": "w1", "action": "rx_amounts", "input": ' + body + "}")
        answer: dict[str, Any] = await socket.receive_json()
        assert answer["type"] == "error", answer
        # past a float's range: the frame's own read refuses it (no id read), as before
        expected = ("bad_request", None) if HUGE in body else ("validation_error", "w1")
        assert (answer["error"]["code"], answer["id"]) == expected, answer
        _no_value(json.dumps(answer))
        await socket.send_text('{"type": "call", "id": "w2", "action": "rx_amounts", "input": {"amount": 1.5}}')
        after: dict[str, Any] = await socket._answer("w2")  # pyright: ignore[reportPrivateUsage]
        assert after["type"] == "result", after


@pytest.mark.parametrize("amount", [TINY, HUGE])
async def test_graphql_answers_invalid_input(client: TestClient, amount: str) -> None:
    """GraphQL's `Decimal` takes a string: it reads it from its text, as the scalar always has."""
    body = await client.graphql("query ($amount: Decimal!) { rxAmounts(amount: $amount) }", {"amount": amount})
    errors: list[dict[str, Any]] = body.get("errors") or []
    assert errors, body
    assert errors[0].get("extensions", {}).get("code") in ("bad_request", "validation_error"), body
    _no_value(json.dumps(body))


@pytest.mark.parametrize("door", ["rest", "tool", "websocket"])
async def test_numbers_past_the_budget_validation_sees_are_refused_on_each_door(client: TestClient, door: str) -> None:
    """A union holding a `Decimal` sees each number (review round 6, Vera H1): at most `_KEEP_MOST` are read, and
    a body with one more is refused as too costly, as a body past the cap is, naming no value."""
    from bast import _json
    from bast.mcp import PATH
    from bast.testing.doors import MCP_HEADERS, rest_routes

    most = _json._KEEP_MOST  # pyright: ignore[reportPrivateUsage]
    for count, read in ((most, True), (most + 1, False)):
        body = '{"values": [' + ",".join(["0.5"] * count) + "]}"
        if door == "rest":
            route = rest_routes(client.app)["rx_union"]
            response = await client.rest.request(route.method, route.path, content=body, headers={"Content-Type": "application/json"})
            assert response.status_code == (200 if read else 422), response.text[:300]
            text = response.text
        elif door == "tool":
            head = '{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "rx_union", "arguments": '
            response = await client.rest.post(PATH, content=head + body + "}}", headers=MCP_HEADERS)
            answer: dict[str, Any] = response.json()
            assert ("error" not in answer) is read, str(answer)[:300]
            text = response.text
        else:
            async with client.websocket() as socket:
                await socket.send_text('{"type": "call", "id": "w1", "action": "rx_union", "input": ' + body + "}")
                frame: dict[str, Any] = await socket.receive_json()
            assert (frame["type"] == "result") is read, str(frame)[:300]
            text = json.dumps(frame)
        if not read:
            assert _json.TOO_COSTLY_MESSAGE in text, text[:300]
            assert "0.5" not in text
