"""A signed upload link in a whole app: it takes up to its own `max_bytes`, past the app's body cap
(`REQUEST_MAX_BYTES`), never past it."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
from pydantic import SecretStr

from bast import Bast, Settings
from bast.storage import disk

KEY = SecretStr("link-body-limit-tests-secret-key-at-least-32-bytes")


async def test_a_link_takes_more_than_request_max_bytes_but_not_more_than_its_own(tmp_path: Path, fresh_process: None) -> None:
    app = Bast(
        modules=["tests.apps.bare"],
        features=["storage"],
        settings=Settings(app_key=KEY, storage_root=str(tmp_path), app_url="http://testserver", request_max_bytes=1024),
    )
    link = await disk().upload_link("big.bin", content_type="application/octet-stream", max_bytes=4096)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        taken = await client.put(link.url, content=b"z" * 4096, headers=dict(link.headers))
        refused = await client.put(link.url, content=b"z" * 4097, headers=dict(link.headers))
        async def chunked() -> AsyncIterator[bytes]:
            for _ in range(4097):
                yield b"z"

        streamed = await client.put(link.url, content=chunked(), headers=dict(link.headers))
    assert taken.status_code == 200, taken.text
    over_link = "The upload is larger than this link allows (4096 bytes)"
    assert [(r.status_code, r.json()["error"]["message"]) for r in (refused, streamed)] == [(413, over_link)] * 2
    assert await disk().read("big.bin") == b"z" * 4096
