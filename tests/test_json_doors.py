"""What clients see of JSON on the doors, pinned across the JSON library switch (ticket 17tnw2bu3tw): the bytes a
REST answer holds, and the refusals for text that is not JSON, on REST, `/mcp`, `/realtime` and `graphql-ws`.

Nesting past `REQUEST_MAX_JSON_DEPTH` is pinned in tests/test_json_depth_doors.py, the body size cap in
tests/test_body_limit.py."""

from typing import Any, Final

import pytest

from bast import Bast, Settings
from bast.mcp import PATH as MCP
from bast.realtime.graphql_ws import ProtocolError as GraphQLProtocolError
from bast.realtime.graphql_ws import parse_message
from bast.realtime.protocol import ProtocolError, parse
from bast.testing.lifespan import running
from tests.support.body import drive
from tests.support.mcp import build_toolbox

TREE: Final = "tests.apps.jsontree"
JSON: Final = {"content-type": "application/json"}
MCP_HEADERS: Final = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
NOT_JSON: Final = {"error": {"code": "validation_error", "message": "The request body is not valid JSON", "details": None}}
REFUSED: Final = [
    b"NaN",
    b'{"tree": {"a": NaN}}',
    b'{"tree": {"a": Infinity}}',
    b'{"tree": {"a": 1.5e400}}',
    b'{"tree": {"a": -1e999}}',
    b"\xef\xbb\xbf{}",
    b'{"tree": {"a": "\xff"}}',
    b'{"tree": {"a": "\\ud800"}}',
    b'{"tree": {"a": 1,}}',
    b'{"tree": {}} {}',
]


@pytest.fixture
def app(fresh_process: None) -> Bast:
    return Bast(modules=[TREE], features=[], settings=Settings())


async def echo(app: Bast, body: bytes) -> Any:
    sent = await drive(app, "/api/echo-tree", [body], headers=JSON)
    assert sent.status == 200, sent.body
    return sent


# --- REST: the bytes of an answer -----------------------------------------------------------------


async def test_rest_answers_keys_in_order_and_text_as_utf8(app: Bast) -> None:
    sent = await echo(app, '{"tree": {"z": 1, "a": "é 😀", "m": [1.0, 2.5, true, null, "\\u0000"]}}'.encode())
    assert sent.body == '{"tree":{"z":1,"a":"é 😀","m":[1.0,2.5,true,null,"\\u0000"]}}'.encode()
    assert sent.headers["content-type"] == "application/json"


async def test_rest_takes_the_last_of_a_repeated_key(app: Bast) -> None:
    sent = await echo(app, b'{"tree": {"a": 1, "a": 2}}')
    assert sent.body == b'{"tree":{"a":2}}'


async def test_rest_reads_an_integer_past_64_bits_as_a_float(app: Bast) -> None:
    sent = await echo(app, b'{"tree": {"big": 18446744073709551616, "max": 18446744073709551615}}')
    assert sent.body == b'{"tree":{"big":1.8446744073709552e+19,"max":18446744073709551615}}'


@pytest.mark.parametrize("body", REFUSED)
async def test_rest_refuses_a_body_that_is_not_json(app: Bast, body: bytes) -> None:
    sent = await drive(app, "/api/echo-tree", [body], headers=JSON)
    assert (sent.status, sent.json()) == (422, NOT_JSON)


# --- MCP ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("extra", [b"NaN", b"1e400", b'"\\ud800"'])
async def test_mcp_refuses_a_body_that_is_not_json(settings: Settings, fresh_process: None, extra: bytes) -> None:
    toolbox = build_toolbox(settings)
    body = b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "echo", "arguments": {"x": ' + extra + b"}}}"
    async with running(toolbox):
        sent = await drive(toolbox, MCP, [body], headers=MCP_HEADERS)
    assert (sent.status, sent.json()) == (400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})


# --- WebSocket protocols --------------------------------------------------------------------------


@pytest.mark.parametrize("text", ['{"type": "ping", "id": NaN}', '{"type": "ping", "id": 1e400}', '{"type": "ping"} 1'])
def test_realtime_refuses_a_message_that_is_not_json(text: str) -> None:
    with pytest.raises(ProtocolError, match="not valid JSON"):
        parse(text, max_depth=64)


@pytest.mark.parametrize("text", ['{"type": "ping", "payload": NaN}', '{"type": "ping", "payload": -1e400}'])
def test_graphql_ws_refuses_a_message_that_is_not_json(text: str) -> None:
    with pytest.raises(GraphQLProtocolError, match="not valid JSON"):
        parse_message(text, max_depth=64)
