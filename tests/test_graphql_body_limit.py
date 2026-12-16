"""The request body cap on the GraphQL door: a JSON operation is capped at `REQUEST_MAX_BYTES`."""

from typing import Final

import pytest

from bast import Bast, Settings
from tests.support.body import drive, padded, split

BARE: Final = "tests.apps.bare"
LIMIT: Final = 2048
JSON: Final = {"content-type": "application/json"}
TOO_LARGE: Final = {
    "error": {"code": "too_large", "message": f"The request body is larger than allowed ({LIMIT} bytes)", "details": None}
}


@pytest.fixture
def app(fresh_process: None) -> Bast:
    """The kernel app: one public query (`quote`), so no caller is needed to reach it."""
    return Bast(modules=[BARE], features=[], settings=Settings(request_max_bytes=LIMIT))


def operation(size: int) -> bytes:
    return padded(
        b'{"query": "query($s: String!) { quote(symbol: $s, quantity: 2) { total } }", "variables": {"s": "',
        b'"}}',
        size,
    )


async def test_over_the_limit_by_content_length_is_413_and_nothing_is_read(app: Bast) -> None:
    body = operation(LIMIT + 1)
    sent = await drive(app, "/graphql", split(body, 256), headers={**JSON, "content-length": str(len(body))})
    assert (sent.status, sent.json(), sent.taken) == (413, TOO_LARGE, 0)


async def test_over_the_limit_while_chunked_is_413_and_the_rest_is_never_read(app: Bast) -> None:
    sent = await drive(app, "/graphql", split(operation(LIMIT * 50), 256), headers=JSON)
    assert (sent.status, sent.json()) == (413, TOO_LARGE)
    assert sent.taken == LIMIT // 256 + 1


@pytest.mark.parametrize("declared", [True, False], ids=["content-length", "chunked"])
async def test_exactly_at_the_limit_is_accepted(app: Bast, declared: bool) -> None:
    headers = {**JSON, "content-length": str(LIMIT)} if declared else JSON
    sent = await drive(app, "/graphql", split(operation(LIMIT), 300), headers=headers)
    assert sent.status == 200, sent.body
    assert sent.json()["data"]["quote"]["total"] == "5.00"


async def test_a_public_query_refuses_an_anonymous_oversized_body(app: Bast) -> None:
    sent = await drive(app, "/graphql", [operation(LIMIT + 1)], headers=JSON)
    assert (sent.status, sent.json()) == (413, TOO_LARGE)


async def test_multipart_without_uploads_is_refused_unread(app: Bast) -> None:
    sent = await drive(app, "/graphql", [b"--x\r\n", b"x" * 100], headers={"content-type": "multipart/form-data; boundary=x"})
    assert (sent.status, sent.taken) == (400, 0)
