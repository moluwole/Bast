"""The request body cap on the MCP door: a JSON-RPC message is capped at `REQUEST_MAX_BYTES`, answered
413 with a JSON-RPC error whose data names `too_large`."""

from typing import Final

import pytest

from bast import Bast, Settings
from bast.mcp import PATH
from bast.testing.lifespan import running
from tests.support.body import drive, padded, split
from tests.support.mcp import build_toolbox

LIMIT: Final = 2048
HEADERS: Final = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
TOO_LARGE: Final = {
    "jsonrpc": "2.0",
    "id": None,
    "error": {"code": -32600, "message": "Request body too large", "data": {"code": "too_large", "max_bytes": LIMIT}},
}


@pytest.fixture
def toolbox(settings: Settings, fresh_process: None) -> Bast:
    """The toolbox app: `echo` is a public tool, so no caller is needed to reach it."""
    return build_toolbox(settings.model_copy(update={"request_max_bytes": LIMIT}))


def call(size: int) -> bytes:
    return padded(
        b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "echo", "arguments": {"text": "',
        b'"}}}',
        size,
    )


async def test_over_the_limit_by_content_length_is_413_and_nothing_is_read(toolbox: Bast) -> None:
    body = call(LIMIT + 1)
    async with running(toolbox):
        sent = await drive(toolbox, PATH, split(body, 256), headers={**HEADERS, "content-length": str(len(body))})
    assert (sent.status, sent.json(), sent.taken) == (413, TOO_LARGE, 0)


async def test_over_every_limit_by_content_length_is_still_the_json_rpc_413(toolbox: Bast) -> None:
    # Over REQUEST_UPLOAD_MAX_BYTES too (the most any route may take): still the door's own answer.
    async with running(toolbox):
        sent = await drive(toolbox, PATH, [b"{}"], headers={**HEADERS, "content-length": str(20 * 1024 * 1024)})
    assert (sent.status, sent.json(), sent.taken) == (413, TOO_LARGE, 0)


async def test_over_the_limit_while_chunked_is_413_and_the_rest_is_never_read(toolbox: Bast) -> None:
    async with running(toolbox):
        sent = await drive(toolbox, PATH, split(call(LIMIT * 50), 256), headers=HEADERS)
    assert (sent.status, sent.json()) == (413, TOO_LARGE)
    assert sent.taken == LIMIT // 256 + 1


@pytest.mark.parametrize("declared", [True, False], ids=["content-length", "chunked"])
async def test_exactly_at_the_limit_is_accepted(toolbox: Bast, declared: bool) -> None:
    headers = {**HEADERS, "content-length": str(LIMIT)} if declared else HEADERS
    async with running(toolbox):
        sent = await drive(toolbox, PATH, split(call(LIMIT), 300), headers=headers)
    assert sent.status == 200, sent.body
    assert sent.json()["result"]["isError"] is False


async def test_a_public_tool_refuses_an_anonymous_oversized_body(toolbox: Bast) -> None:
    async with running(toolbox):
        sent = await drive(toolbox, PATH, [call(LIMIT + 1)], headers=HEADERS)
    assert (sent.status, sent.json()) == (413, TOO_LARGE)


async def test_the_default_limit_is_one_mebibyte(settings: Settings, fresh_process: None) -> None:
    toolbox = build_toolbox(settings)
    async with running(toolbox):
        at = await drive(toolbox, PATH, split(call(1024 * 1024), 65536), headers=HEADERS)
        over = await drive(toolbox, PATH, split(call(1024 * 1024 + 1), 65536), headers=HEADERS)
    assert (at.status, over.status, over.json()["error"]["data"]["max_bytes"]) == (200, 413, 1024 * 1024)
