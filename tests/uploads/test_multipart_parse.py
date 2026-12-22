"""`parse_multipart` on a body arriving in small chunks: file data reaches its spool with few thread
hops (written inline while in memory, in batches once on disk), every byte in order; a form field
is capped; and a spool still in memory is read without a thread hop."""

import asyncio
import os
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from starlette.requests import Request
from starlette.types import Message

from bast import _json
from bast.errors import InvalidInput
from bast.uploads.multipart import MAX_FIELD_BYTES, SPOOL_MEMORY_BYTES, close_spools, parse_multipart
from bast.uploads.upload import SpooledPart, Upload

BOUNDARY = b"xx"


def _request(body: bytes, chunk: int) -> Request:
    chunks = [body[i : i + chunk] for i in range(0, len(body), chunk)]

    async def receive() -> Message:
        data = chunks.pop(0) if chunks else b""
        return {"type": "http.request", "body": data, "more_body": bool(chunks)}

    headers = [(b"content-type", b"multipart/form-data; boundary=" + BOUNDARY)]
    return Request({"type": "http", "method": "POST", "headers": headers}, receive)


def _body(*parts: tuple[bytes, bytes]) -> bytes:
    """`(disposition parameters, content)` parts, as one multipart body."""
    out = b"".join(b"--" + BOUNDARY + b"\r\nContent-Disposition: form-data; " + head + b"\r\n\r\n" + data + b"\r\n" for head, data in parts)
    return out + b"--" + BOUNDARY + b"--\r\n"


@pytest.fixture
def hops(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Every `asyncio.to_thread` call made, by the name of the function sent to the thread."""
    made: list[str] = []
    real = asyncio.to_thread

    def counting(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Awaitable[Any]:
        made.append(getattr(func, "__name__", repr(func)))
        return real(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", counting)
    yield made


async def test_file_on_disk_written_in_batches(hops: list[str]) -> None:
    content = os.urandom(4 * 1024 * 1024)
    body = _body((b'name="file"; filename="a.bin"', content), (b'name="note"', b"after"))
    raw, spools = await parse_multipart(_request(body, 16 * 1024), max_bytes=len(body), max_json_depth=64, file_fields=frozenset({"file"}))
    try:
        part = raw["file"]
        assert isinstance(part, SpooledPart) and part.size == len(content)
        part.file.seek(0)
        assert part.file.read() == content
        assert raw["note"] == "after"
        # 256 batches of 16 KB would be a hop each; batched, about one per 256 KB written to disk.
        assert len(hops) <= (len(content) - SPOOL_MEMORY_BYTES) // (256 * 1024) + 2, len(hops)
    finally:
        close_spools(spools)


async def test_file_in_memory_written_without_a_hop(hops: list[str]) -> None:
    content = os.urandom(SPOOL_MEMORY_BYTES // 2)
    body = _body((b'name="file"; filename="a.bin"', content))
    raw, spools = await parse_multipart(_request(body, 16 * 1024), max_bytes=len(body), max_json_depth=64, file_fields=frozenset({"file"}))
    try:
        assert hops == []
        raw["file"].file.seek(0)
        assert raw["file"].file.read() == content
    finally:
        close_spools(spools)


async def test_two_files_each_get_their_own_bytes(hops: list[str]) -> None:
    first, second = os.urandom(1_500_000), os.urandom(700_000)
    body = _body((b'name="files"; filename="a"', first), (b'name="files"; filename="b"', second))
    raw, spools = await parse_multipart(
        _request(body, 16 * 1024), max_bytes=len(body), max_json_depth=64, file_fields=frozenset({"files"}), many=frozenset({"files"})
    )
    try:
        got = []
        for part in raw["files"]:
            part.file.seek(0)
            got.append(part.file.read())
        assert got == [first, second]
    finally:
        close_spools(spools)


async def test_form_field_over_the_field_cap_refused() -> None:
    body = _body((b'name="note"', b"x" * (MAX_FIELD_BYTES + 1)))
    with pytest.raises(InvalidInput) as caught:
        await parse_multipart(_request(body, 64 * 1024), max_bytes=len(body) + 1, max_json_depth=64, file_fields=frozenset({"file"}))
    assert caught.value.details == {"note": [{"code": "too_large", "message": "Too large"}]}
    body = _body((b'name="note"', b"x" * MAX_FIELD_BYTES))
    raw, _ = await parse_multipart(_request(body, 64 * 1024), max_bytes=len(body) + 1, max_json_depth=64, file_fields=frozenset({"file"}))
    assert raw["note"] == "x" * MAX_FIELD_BYTES


async def test_spool_in_memory_read_without_a_hop(hops: list[str]) -> None:
    from tempfile import SpooledTemporaryFile

    small: SpooledTemporaryFile[bytes] = SpooledTemporaryFile(max_size=SPOOL_MEMORY_BYTES)
    small.write(b"a" * 200_000)
    big: SpooledTemporaryFile[bytes] = SpooledTemporaryFile(max_size=SPOOL_MEMORY_BYTES)
    big.write(b"b" * (SPOOL_MEMORY_BYTES + 1))
    try:
        in_memory = Upload._from_spool(SpooledPart(None, "text/plain", 200_000, small))  # pyright: ignore[reportPrivateUsage]
        assert await in_memory.read() == b"a" * 200_000
        assert hops == []
        on_disk = Upload._from_spool(SpooledPart(None, "text/plain", SPOOL_MEMORY_BYTES + 1, big))  # pyright: ignore[reportPrivateUsage]
        assert await on_disk.read() == b"b" * (SPOOL_MEMORY_BYTES + 1)
        assert hops  # a spool on disk reads in a thread
    finally:
        small.close()
        big.close()


async def test_a_form_field_nested_past_the_json_depth_cap_is_refused_before_it_is_decoded() -> None:
    body = _body((b'name="note"', b"[" * 5000 + b"]" * 5000))
    with pytest.raises(InvalidInput) as caught:
        await parse_multipart(_request(body, 64 * 1024), max_bytes=len(body), max_json_depth=64, file_fields=frozenset({"file"}))
    assert (str(caught.value), caught.value.details) == (
        "The JSON is nested more deeply than allowed (64 levels)",
        {"note": [{"code": "nested_too_deeply", "message": "Nested too deeply"}]},
    )
    body = _body((b'name="note"', b"[" * 64 + b"]" * 64))
    raw, _ = await parse_multipart(_request(body, 64 * 1024), max_bytes=len(body), max_json_depth=64, file_fields=frozenset({"file"}))
    assert raw["note"] == _json.loads(b"[" * 64 + b"]" * 64)


async def test_a_text_field_is_never_measured() -> None:
    """A `str` parameter keeps the string sent, nothing decoded: its brackets are only text."""
    body = _body((b'name="note"', b"[" * 5000))
    raw, _ = await parse_multipart(
        _request(body, 64 * 1024), max_bytes=len(body), max_json_depth=64, file_fields=frozenset({"file"}), text_fields=frozenset({"note"})
    )
    assert raw["note"] == "[" * 5000
