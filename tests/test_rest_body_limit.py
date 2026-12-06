"""The request body cap on the REST door: `REQUEST_MAX_BYTES` for every route without an upload."""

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
    """The kernel app: one public action (`/api/quote`), so no caller is needed to reach it."""
    return Bast(modules=[BARE], features=[], settings=Settings(request_max_bytes=LIMIT))


def quote(size: int) -> bytes:
    return padded(b'{"symbol": "', b'", "quantity": 2}', size)


async def test_over_the_limit_by_content_length_is_413_and_nothing_is_read(app: Bast) -> None:
    body = quote(LIMIT + 1)
    sent = await drive(app, "/api/quote", split(body, 256), headers={**JSON, "content-length": str(len(body))})
    assert (sent.status, sent.json(), sent.taken) == (413, TOO_LARGE, 0)


async def test_over_the_limit_while_chunked_is_413_and_the_rest_is_never_read(app: Bast) -> None:
    chunks = split(quote(LIMIT * 50), 256)  # 100 KB, no Content-Length
    sent = await drive(app, "/api/quote", chunks, headers=JSON)
    assert (sent.status, sent.json()) == (413, TOO_LARGE)
    assert sent.taken == LIMIT // 256 + 1  # stopped at the chunk that passed it: memory stays bounded


@pytest.mark.parametrize("declared", [True, False], ids=["content-length", "chunked"])
async def test_exactly_at_the_limit_is_accepted(app: Bast, declared: bool) -> None:
    body = quote(LIMIT)
    headers = {**JSON, "content-length": str(LIMIT)} if declared else JSON
    sent = await drive(app, "/api/quote", split(body, 300), headers=headers)
    assert sent.status == 200, sent.body
    assert sent.json()["total"] == "5.00"


async def test_a_public_route_refuses_an_anonymous_oversized_body(app: Bast) -> None:
    # No credentials at all: the body is refused before any caller is resolved.
    sent = await drive(app, "/api/quote", [b"x" * (LIMIT + 1)])
    assert (sent.status, sent.json()) == (413, TOO_LARGE)


async def test_multipart_on_a_route_without_an_upload_is_refused_unread(app: Bast) -> None:
    chunks = [b"--x\r\n", b"x" * 100, b"--x--\r\n"]
    sent = await drive(app, "/api/quote", chunks, headers={"content-type": "multipart/form-data; boundary=x"})
    assert (sent.status, sent.json()["error"]["code"], sent.taken) == (415, "unsupported_media_type", 0)


async def test_the_default_limit_is_one_mebibyte(fresh_process: None) -> None:
    app = Bast(modules=[BARE], features=[], settings=Settings())
    at = await drive(app, "/api/quote", split(quote(1024 * 1024), 65536), headers=JSON)
    over = await drive(app, "/api/quote", split(quote(1024 * 1024 + 1), 65536), headers=JSON)
    assert (at.status, over.status) == (200, 413)
