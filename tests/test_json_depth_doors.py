"""`REQUEST_MAX_JSON_DEPTH` on the HTTP doors: JSON nested past the cap is refused as malformed input before
it is decoded (no 500, no traceback), on REST, GraphQL over HTTP and `/mcp`; JSON at the cap is served.

The WebSocket doors' tests are with their protocols (tests/realtime/test_protocol.py,
tests/subscriptions/test_protocol.py)."""

import logging
from typing import Any, Final

import pytest

from bast import Bast, Settings, _json
from bast.errors import ConfigurationError
from bast.mcp import PATH as MCP
from bast.testing.lifespan import running
from tests.support.body import drive
from tests.support.mcp import build_toolbox

TREE: Final = "tests.apps.jsontree"
JSON: Final = {"content-type": "application/json"}
MCP_HEADERS: Final = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
DEPTHS: Final = [65, 300, 1025, 100_000]
"""Just past the cap; past the JSON codec's encoder (255) and decoder (about 200); 1025; the ticket's (inside 1 MiB)."""
TOO_DEEP: Final = "The JSON is nested more deeply than allowed (64 levels)"


def tree(depth: int) -> bytes:
    """A JSON object `depth` deep: `{"a": {"a": … {}}}`."""
    return b'{"a":' * (depth - 1) + b"{}" + b"}" * (depth - 1)


def nested(depth: int) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for _ in range(depth - 1):
        value = {"a": value}
    return value


@pytest.fixture
def app(fresh_process: None) -> Bast:
    return Bast(modules=[TREE], features=[], settings=Settings())


@pytest.fixture
def no_errors(caplog: pytest.LogCaptureFixture) -> Any:
    caplog.set_level(logging.WARNING)
    yield
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


def graphql(variables: bytes) -> bytes:
    return b'{"query": "query($t: JSON!) { echoTree(tree: $t) }", "variables": {"t": ' + variables + b"}}"


# --- REST -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("depth", DEPTHS)
async def test_rest_refuses_a_body_nested_past_the_cap(app: Bast, no_errors: None, depth: int) -> None:
    sent = await drive(app, "/api/echo-tree", [b'{"tree": ' + tree(depth) + b"}"], headers=JSON)
    assert (sent.status, sent.json()["error"]["code"], sent.json()["error"]["message"]) == (422, "validation_error", TOO_DEEP)


async def test_rest_serves_a_body_at_the_cap(app: Bast, no_errors: None) -> None:
    sent = await drive(app, "/api/echo-tree", [b'{"tree": ' + tree(63) + b"}"], headers=JSON)
    assert (sent.status, sent.json()) == (200, {"tree": nested(63)})


# --- GraphQL over HTTP ----------------------------------------------------------------------------


@pytest.mark.parametrize("depth", DEPTHS)
async def test_graphql_refuses_variables_nested_past_the_cap(app: Bast, no_errors: None, depth: int) -> None:
    sent = await drive(app, "/graphql", [graphql(tree(depth))], headers=JSON)
    assert (sent.status, sent.json()) == (400, {"error": {"code": "bad_request", "message": TOO_DEEP, "details": None}})


@pytest.mark.parametrize("depth", DEPTHS)
async def test_graphql_refuses_any_part_of_the_body_nested_past_the_cap(app: Bast, no_errors: None, depth: int) -> None:
    body = b'{"query": "{ __typename }", "extensions": {"x": ' + b"[" * depth + b"]" * depth + b"}}"
    sent = await drive(app, "/graphql", [body], headers=JSON)
    assert (sent.status, sent.json()["error"]["message"]) == (400, TOO_DEEP)


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-32-le"])
async def test_graphql_refuses_a_body_not_in_utf8(app: Bast, no_errors: None, encoding: str) -> None:
    """The standard library's `json` would decode these, and a byte of a character could hide a quote from the
    depth scan (U+2241 is `41 22` in UTF-16-LE): the body is decoded as strict UTF-8 first."""
    deep = "[" * 100_000 + '"\u2241"' + "]" * 100_000
    text = '{"query": "{ __typename }", "extensions": {"a": "\u2241", "b": ' + deep + "}}"
    sent = await drive(app, "/graphql", [text.encode(encoding)], headers=JSON)
    assert (sent.status, sent.json()) == (
        400,
        {"error": {"code": "bad_request", "message": "Unable to parse request body as JSON", "details": None}},
    )


async def test_graphql_serves_variables_at_the_cap(app: Bast, no_errors: None) -> None:
    # The body is `{"variables": {"t": …}}`: the variable's value sits two levels below the root.
    sent = await drive(app, "/graphql", [graphql(tree(62))], headers=JSON)
    assert (sent.status, sent.json()) == (200, {"data": {"echoTree": {"tree": nested(62)}}})


async def test_the_cap_is_a_setting(fresh_process: None, no_errors: None) -> None:
    app = Bast(modules=[TREE], features=[], settings=Settings(request_max_json_depth=8))
    sent = await drive(app, "/graphql", [graphql(tree(7))], headers=JSON)
    assert sent.status == 400
    assert sent.json()["error"]["message"] == "The JSON is nested more deeply than allowed (8 levels)"
    sent = await drive(app, "/graphql", [graphql(tree(6))], headers=JSON)
    assert sent.status == 200


async def test_the_highest_cap_serves_an_object_and_an_array_at_it(fresh_process: None, no_errors: None) -> None:
    """At `REQUEST_MAX_JSON_DEPTH=200` (the most allowed), a body of objects or of arrays 200 deep still decodes:
    the JSON codec reads 201 levels of arrays but only 200 of objects."""
    app = Bast(modules=[TREE], features=[], settings=Settings(request_max_json_depth=200))
    sent = await drive(app, "/api/echo-tree", [b'{"tree": ' + tree(199) + b"}"], headers=JSON)
    assert (sent.status, sent.json()) == (200, {"tree": nested(199)})
    array = b"[" * 198 + b"]" * 198
    sent = await drive(app, "/api/echo-tree", [b'{"tree": {"a": ' + array + b"}}"], headers=JSON)
    assert sent.status == 200


@pytest.mark.parametrize("value", [0, 201])
def test_the_cap_is_bounded(value: int) -> None:
    with pytest.raises(ConfigurationError, match="REQUEST_MAX_JSON_DEPTH"):
        Settings(request_max_json_depth=value)


# --- MCP ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("depth", DEPTHS)
async def test_mcp_refuses_a_body_nested_past_the_cap(settings: Settings, fresh_process: None, no_errors: None, depth: int) -> None:
    toolbox = build_toolbox(settings)
    body = (
        b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "echo", "arguments": {"text": "x", "extra": '
        + b"[" * depth
        + b"]" * depth
        + b"}}}"
    )
    async with running(toolbox):
        sent = await drive(toolbox, MCP, [body], headers=MCP_HEADERS)
    assert (sent.status, sent.json()) == (
        400,
        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error", "data": {"code": "bad_request", "max_depth": 64}}},
    )


def test_the_tree_helpers_agree() -> None:
    assert _json.loads(tree(5)) == nested(5)
