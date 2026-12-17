"""`bast.validation`'s problems are the same on every door: code, field and message on REST, GraphQL, MCP, the
`/realtime` WebSocket and an internal call."""

import sys
from collections.abc import AsyncIterator
from typing import Any

import pytest

from bast import Bast
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.result import Via

APP = "tests.apps.validation_doors"
DOORS: tuple[Via, ...] = ("rest", "graphql", "tool", "websocket", "internal")
SELECTION = "value errors { code field message }"

NAME_PROBLEM: dict[str, Any] = {
    "code": "INVALID_INPUT",
    "field": "name",
    "message": "Enter a name (up to 10 characters, with at least one letter or number, and without line breaks).",
}
PHONE_PROBLEM: dict[str, Any] = {
    "code": "INVALID_PHONE_NUMBER",
    "field": "phoneNumber",
    "message": "Enter a phone number in international format, starting with + and the country code.",
}


@pytest.fixture
async def client(settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    sys.modules.pop(APP, None)
    app = Bast(modules=[APP], features=("mcp", "realtime"), settings=settings)
    async with TestClient(app) as running:
        yield running


async def answer(client: TestClient, action: str, argument: str, value: str, via: Via) -> dict[str, Any]:
    """The action's `{value, errors}` on `via`, with GraphQL's `data` in the other doors' shape."""
    if via != "graphql":
        return (await client.call(action, {argument: value}, via=via)).ok()
    camel = "".join(part.title() if i else part for i, part in enumerate(action.split("_")))
    arg = "".join(part.title() if i else part for i, part in enumerate(argument.split("_")))
    body = await client.graphql(f"mutation($v: String!) {{ {camel}({arg}: $v) {{ {SELECTION} }} }}", {"v": value})
    assert "errors" not in body, body
    return body["data"][camel]


@pytest.mark.parametrize("via", DOORS)
async def test_a_refused_name_is_the_same_problem_on_every_door(client: TestClient, via: Via) -> None:
    got = await answer(client, "check_name", "name", "x" * 11, via)
    assert got["value"] == "x" * 11
    assert [{k: e[k] for k in ("code", "field", "message")} for e in got["errors"]] == [NAME_PROBLEM]


@pytest.mark.parametrize("via", DOORS)
async def test_a_refused_phone_is_the_same_problem_on_every_door(client: TestClient, via: Via) -> None:
    got = await answer(client, "check_phone", "phone_number", "08012345678", via)
    assert [{k: e[k] for k in ("code", "field", "message")} for e in got["errors"]] == [PHONE_PROBLEM]


@pytest.mark.parametrize("via", DOORS)
async def test_a_good_value_has_no_problems_on_every_door(client: TestClient, via: Via) -> None:
    assert (await answer(client, "check_name", "name", " Ada ", via)) == {"value": "Ada", "errors": []}
    assert (await answer(client, "check_phone", "phone_number", "+234 801 234 5678", via)) == {
        "value": "+2348012345678",
        "errors": [],
    }
