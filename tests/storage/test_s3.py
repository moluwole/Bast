"""The S3 disk against a fake client (request shapes, multipart, error mapping, per-loop clients) and
against local signing (credential chain, provider endpoints). The real service is `test_s3_server.py`."""

import asyncio
import contextlib
import errno
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError, NoCredentialsError

from bast.errors import ConfigurationError
from bast.settings import Settings
from bast.storage import FileChanged, StoredFile
from bast.storage import s3 as s3_module
from bast.storage.s3 import S3Disk

MIB = 1024 * 1024
ETAG = '"0a1b2c"'
MODIFIED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
BARE_F = "attachment; filename=\"f\"; filename*=UTF-8''f"  # key "f": its basename


class FakeBody:
    def __init__(self, data: bytes, *, fail_after: int | None = None) -> None:
        self.data = data
        self.fail_after = fail_after
        self.closed = False

    async def read(self) -> bytes:
        if self.fail_after is not None:
            raise EndpointConnectionError(endpoint_url="https://secret.example/key?sig=zzz")
        return self.data

    async def iter_chunks(self, chunk_size: int) -> AsyncIterator[bytes]:
        for start in range(0, len(self.data), chunk_size):
            if self.fail_after is not None and start >= self.fail_after:
                raise EndpointConnectionError(endpoint_url="https://secret.example/key?sig=zzz")
            yield self.data[start : start + chunk_size]

    def close(self) -> None:
        self.closed = True

    async def __aenter__(self) -> "FakeBody":
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.close()


class FakeClient:
    """Records every call; `failures` maps an operation name to an exception to raise."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.failures: dict[str, BaseException] = {}
        self.objects: dict[str, dict[str, Any]] = {}
        self.body: FakeBody | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.exited = False
        self.checks_conditions = True

    def _record(self, call: str, /, **params: Any) -> None:
        self.calls.append((call, params))
        failure = self.failures.get(call)
        if failure is not None:
            raise failure

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    def params(self, operation: str) -> list[dict[str, Any]]:
        return [params for name, params in self.calls if name == operation]

    async def put_object(self, **params: Any) -> dict[str, Any]:
        self._record("put_object", **params)
        return {"ETag": '"x"'}

    async def get_object(self, **params: Any) -> dict[str, Any]:
        self._record("get_object", **params)
        stored = self.objects.get(params["Key"], {})
        self.body = FakeBody(stored.get("Body", b"0123456789" * 100))
        kind = stored.get("ContentType", "text/plain")
        return {"Body": self.body, "ContentType": kind, "ETag": stored.get("ETag", ETAG), "LastModified": stored.get("LastModified", MODIFIED)}

    async def head_object(self, **params: Any) -> dict[str, Any]:
        self._record("head_object", **params)
        head = {"ContentLength": 5, "ContentType": "text/plain", "ETag": ETAG, "LastModified": MODIFIED}
        return {name: value for name, value in {**head, **self.objects.get(params["Key"], {})}.items() if value is not None}

    async def copy_object(self, **params: Any) -> dict[str, Any]:
        self._record("copy_object", **params)
        if self.checks_conditions and params.get("CopySourceIfMatch") != ETAG:
            raise _error("PreconditionFailed", 412, "CopyObject")
        return {"CopyObjectResult": {"ETag": ETAG}}

    async def delete_object(self, **params: Any) -> dict[str, Any]:
        self._record("delete_object", **params)
        return {}

    async def create_multipart_upload(self, **params: Any) -> dict[str, Any]:
        self._record("create_multipart_upload", **params)
        return {"UploadId": "upload-1"}

    async def upload_part(self, **params: Any) -> dict[str, Any]:
        self._record("upload_part", **{**params, "Body": len(params["Body"])})
        return {"ETag": f'"part-{params["PartNumber"]}"'}

    async def complete_multipart_upload(self, **params: Any) -> dict[str, Any]:
        self._record("complete_multipart_upload", **params)
        return {}

    async def abort_multipart_upload(self, **params: Any) -> dict[str, Any]:
        self._record("abort_multipart_upload", **params)
        return {}

    async def generate_presigned_url(self, operation: str, **params: Any) -> str:
        self._record("generate_presigned_url", operation=operation, **params)
        return "https://fake.example/signed?X-Amz-Signature=abc"

    async def generate_presigned_post(self, **params: Any) -> dict[str, Any]:
        self._record("generate_presigned_post", **params)
        return {"url": "https://fake.example/my-bucket", "fields": {**params["Fields"], "key": params["Key"], "policy": "p"}}


class FakeContext:
    def __init__(self, client: FakeClient) -> None:
        self.client = client

    async def __aenter__(self) -> FakeClient:
        self.client.loop = asyncio.get_running_loop()
        return self.client

    async def __aexit__(self, *exc: object) -> None:
        self.client.exited = True


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> list[FakeClient]:
    """The clients the disk made, in order."""
    made: list[FakeClient] = []

    def create_client(**settings: Any) -> FakeContext:
        client = FakeClient()
        client.settings = settings  # type: ignore[attr-defined]
        made.append(client)
        return FakeContext(client)

    monkeypatch.setattr(s3_module, "_create_client", create_client)
    return made


def _disk(**options: Any) -> S3Disk:
    return S3Disk("spaces", bucket="my-bucket", key="AKIAEXAMPLEKEY", secret="very-secret-value", **options)


def _error(code: str, status: int, operation: str = "GetObject") -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": "secret-bucket/secret-key sig=zzz"}, "ResponseMetadata": {"HTTPStatusCode": status}},
        operation,
    )


async def _stream(total: int, *, block: int = MIB, fail_at: int | None = None) -> AsyncIterator[bytes]:
    sent = 0
    while sent < total:
        if fail_at is not None and sent >= fail_at:
            raise RuntimeError("source broke")
        size = min(block, total - sent)
        yield b"x" * size
        sent += size


async def test_s3_request_shapes(fake: list[FakeClient]) -> None:
    disk = _disk()
    stored = await disk.put("docs/a.txt", b"hello", content_type="text/plain")
    client = fake[0]
    assert stored.size == 5 and stored.content_type == "text/plain" and stored.disk == "spaces"
    assert client.params("put_object") == [
        {"Bucket": "my-bucket", "Key": "docs/a.txt", "Body": b"hello", "ContentType": "text/plain"}
    ]

    await disk.put("plain.bin", b"x")
    assert client.params("put_object")[1]["ContentType"] == "binary/octet-stream"

    assert await disk.read("docs/a.txt") == b"0123456789" * 100
    assert client.params("get_object")[0] == {"Bucket": "my-bucket", "Key": "docs/a.txt"}
    assert await disk.exists("docs/a.txt")
    assert await disk.size("docs/a.txt") == 5
    info = await disk.info("docs/a.txt")
    assert (info.size, info.content_type) == (5, "text/plain")
    assert (await disk.info("plain.bin")).content_type == "text/plain"  # whatever the fake's head says
    client.objects["x"] = {"ContentType": "binary/octet-stream"}
    assert (await disk.info("x")).content_type is None
    await disk.delete("docs/a.txt")
    assert client.params("delete_object") == [{"Bucket": "my-bucket", "Key": "docs/a.txt"}]
    await disk.close()
    assert client.exited


async def test_s3_paths_are_cleaned_into_keys(fake: list[FakeClient]) -> None:
    disk = _disk()
    for bad in ("../x", "/abs", "a//b", "a\\b", ""):
        with pytest.raises(ValueError):
            await disk.put(bad, b"x")
    assert not fake or fake[0].calls == []
    await disk.close()


async def test_s3_content_type_is_checked_on_put_and_upload_link(fake: list[FakeClient]) -> None:
    disk = _disk()
    with pytest.raises(ValueError):
        await disk.put("a", b"x", content_type="text/html,image/png")
    with pytest.raises(ValueError):
        await disk.put("a", _stream(10), content_type="bad")
    with pytest.raises(ValueError):
        await disk.upload_link("a", content_type="text/plain\r\nX: y", max_bytes=10)
    assert not fake or fake[0].calls == []
    await disk.close()


async def test_s3_small_streams_use_one_put_object(fake: list[FakeClient]) -> None:
    disk = _disk()
    stored = await disk.put("s.bin", _stream(3 * MIB), content_type="application/octet-stream")
    client = fake[0]
    assert stored.size == 3 * MIB
    assert client.names() == ["put_object"]
    assert len(client.params("put_object")[0]["Body"]) == 3 * MIB
    await disk.close()


async def test_s3_multipart_for_large_streams(fake: list[FakeClient]) -> None:
    disk = _disk()
    stored = await disk.put("big.bin", _stream(20 * MIB), content_type="video/mp4")
    client = fake[0]
    assert stored.size == 20 * MIB
    assert client.names() == [
        "create_multipart_upload", "upload_part", "upload_part", "upload_part", "complete_multipart_upload"
    ]
    assert client.params("create_multipart_upload") == [{"Bucket": "my-bucket", "Key": "big.bin", "ContentType": "video/mp4"}]
    assert [p["Body"] for p in client.params("upload_part")] == [8 * MIB, 8 * MIB, 4 * MIB]
    assert [p["PartNumber"] for p in client.params("upload_part")] == [1, 2, 3]
    assert all(p["UploadId"] == "upload-1" for p in client.params("upload_part"))
    complete = client.params("complete_multipart_upload")[0]
    assert complete["MultipartUpload"] == {
        "Parts": [{"ETag": '"part-1"', "PartNumber": 1}, {"ETag": '"part-2"', "PartNumber": 2}, {"ETag": '"part-3"', "PartNumber": 3}]
    }
    await disk.close()


async def test_s3_multipart_exact_multiple_of_part_size(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.put("big.bin", _stream(16 * MIB + 1, block=MIB))
    client = fake[0]
    assert [p["Body"] for p in client.params("upload_part")] == [8 * MIB, 8 * MIB, 1]
    await disk.close()


async def test_s3_multipart_is_aborted_when_the_source_fails(fake: list[FakeClient]) -> None:
    disk = _disk()
    with pytest.raises(RuntimeError, match="source broke"):
        await disk.put("big.bin", _stream(30 * MIB, fail_at=12 * MIB))
    client = fake[0]
    assert "complete_multipart_upload" not in client.names()
    assert client.params("abort_multipart_upload") == [{"Bucket": "my-bucket", "Key": "big.bin", "UploadId": "upload-1"}]
    await disk.close()


async def test_s3_multipart_is_aborted_when_a_part_fails(fake: list[FakeClient]) -> None:
    disk = _disk()

    # the second part fails: arm the failure after the first part has gone
    original = FakeClient.upload_part

    async def flaky(self: FakeClient, **params: Any) -> dict[str, Any]:
        if params["PartNumber"] == 2:
            self.failures["upload_part"] = _error("SlowDown", 503, "UploadPart")
        return await original(self, **params)

    FakeClient.upload_part = flaky  # type: ignore[method-assign]
    try:
        with pytest.raises(OSError) as info:
            await disk.put("big.bin", _stream(30 * MIB))
    finally:
        FakeClient.upload_part = original  # type: ignore[method-assign]
    client = fake[0]
    assert "complete_multipart_upload" not in client.names()
    assert len(client.params("abort_multipart_upload")) == 1
    assert "big.bin" in str(info.value)
    await disk.close()


async def test_s3_multipart_is_aborted_on_cancellation(fake: list[FakeClient]) -> None:
    disk = _disk()
    gate = asyncio.Event()

    async def slow() -> AsyncIterator[bytes]:
        yield b"x" * (9 * MIB)
        yield b"x" * (9 * MIB)
        gate.set()
        await asyncio.sleep(60)
        yield b"x"

    task = asyncio.create_task(disk.put("big.bin", slow()))
    await gate.wait()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    client = fake[0]
    assert len(client.params("abort_multipart_upload")) == 1
    assert "complete_multipart_upload" not in client.names()
    await disk.close()


async def test_s3_a_failed_abort_does_not_hide_the_original_error(fake: list[FakeClient]) -> None:
    disk = _disk()

    async def source() -> AsyncIterator[bytes]:
        yield b"x" * (9 * MIB)
        raise RuntimeError("source broke")

    await disk.put("warm", b"x")  # creates the client
    fake[0].failures["abort_multipart_upload"] = _error("InternalError", 500)
    with pytest.raises(RuntimeError, match="source broke"):
        await disk.put("big.bin", source())
    await disk.close()


async def test_s3_stream_yields_chunks_and_closes_the_body_when_the_consumer_stops(fake: list[FakeClient]) -> None:
    disk = _disk()
    seen: list[bytes] = []
    generator = disk.stream("a.bin", chunk_size=300)
    async for chunk in generator:
        seen.append(chunk)
        break
    await generator.aclose()  # type: ignore[attr-defined]
    assert len(seen[0]) == 300
    assert fake[0].body is not None and fake[0].body.closed
    chunks = [chunk async for chunk in disk.stream("a.bin", chunk_size=300)]
    assert [len(chunk) for chunk in chunks] == [300, 300, 300, 100]
    assert fake[0].body.closed
    await disk.close()


async def test_s3_read_closes_the_body(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.read("a.bin")
    assert fake[0].body is not None and fake[0].body.closed
    await disk.close()


async def test_s3_a_stream_that_breaks_midway_raises_a_clean_oserror(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.exists("warm")
    client = fake[0]
    original = client.get_object

    async def broken(**params: Any) -> dict[str, Any]:
        response = await original(**params)
        assert client.body is not None
        client.body.fail_after = 300
        return response

    client.get_object = broken  # type: ignore[method-assign]
    received: list[bytes] = []
    with pytest.raises(OSError) as info:
        async for chunk in disk.stream("a.bin", chunk_size=300):
            received.append(chunk)
    assert len(received) == 1
    text = str(info.value)
    assert "a.bin" in text and "secret.example" not in text and "zzz" not in text
    assert client.body is not None and client.body.closed
    await disk.close()


@pytest.mark.parametrize(
    ("failure", "kind"),
    [
        (_error("NoSuchKey", 404), FileNotFoundError),
        (_error("404", 404, "HeadObject"), FileNotFoundError),
        (_error("NotFound", 404, "HeadObject"), FileNotFoundError),
        (_error("AccessDenied", 403), PermissionError),
        (_error("InvalidAccessKeyId", 403), PermissionError),
        (_error("SignatureDoesNotMatch", 403), PermissionError),
        (NoCredentialsError(), PermissionError),
        (_error("SlowDown", 503), OSError),
        (_error("Throttling", 400), OSError),
        (_error("RequestLimitExceeded", 400), OSError),
        (_error("InternalError", 500), OSError),
        (_error("NoSuchBucket", 404), OSError),
        (_error("InvalidRequest", 400), OSError),
        (EndpointConnectionError(endpoint_url="https://secret.example/k?sig=zzz"), OSError),
        (ConnectTimeoutError(endpoint_url="https://secret.example/k?sig=zzz"), OSError),
        (ConnectionResetError("reset by https://secret.example"), OSError),
        (TimeoutError(), OSError),
    ],
)
async def test_s3_errors_classified_and_secret_free(
    fake: list[FakeClient], failure: BaseException, kind: type[OSError]
) -> None:
    disk = _disk()
    await disk.exists("warm")
    client = fake[0]
    for operation in ("get_object", "head_object", "put_object", "delete_object"):
        client.failures[operation] = failure
    calls = (
        lambda: disk.read("dir/file.txt"),
        lambda: disk.size("dir/file.txt"),
        lambda: disk.info("dir/file.txt"),
        lambda: disk.put("dir/file.txt", b"x"),
        lambda: disk.delete("dir/file.txt"),
    )
    for call in calls:
        with pytest.raises(OSError) as info:
            await call()
        error = info.value
        if kind is OSError:
            assert type(error) not in (FileNotFoundError, PermissionError)
        elif type(error) is not kind:
            # a missing file is not an error for delete; everything else maps exactly
            pytest.fail(f"{call} raised {type(error).__name__}, wanted {kind.__name__}")
        text = str(error)
        assert "dir/file.txt" in text
        for secret in ("AKIAEXAMPLEKEY", "very-secret-value", "my-bucket", "secret-key", "secret.example", "zzz", "sig="):
            assert secret not in text
        assert error.__cause__ is None and error.__context__ is None
    await disk.close()


async def test_s3_missing_file_is_false_for_exists_and_quiet_for_delete(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.exists("warm")
    fake[0].failures["head_object"] = _error("404", 404, "HeadObject")
    assert not await disk.exists("nope")
    fake[0].failures["head_object"] = _error("403", 403, "HeadObject")
    with pytest.raises(PermissionError):
        await disk.exists("nope")
    await disk.close()


async def test_s3_download_link_forces_a_safe_type_and_attachment(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.exists("warm")
    client = fake[0]

    def stored(content_type: str) -> None:
        client.objects["f"] = {"ContentType": content_type}

    stored("text/html")
    url = await disk.download_link("f", expires_in=timedelta(minutes=5))
    assert url.startswith("https://fake.example/signed")
    sign = client.params("generate_presigned_url")[-1]
    assert sign["operation"] == "get_object"
    assert sign["ExpiresIn"] == 300
    assert sign["Params"]["Bucket"] == "my-bucket" and sign["Params"]["Key"] == "f"
    assert sign["Params"]["ResponseContentType"] == "application/octet-stream"
    assert sign["Params"]["ResponseContentDisposition"] == BARE_F

    stored("image/png")
    await disk.download_link("f")
    params = client.params("generate_presigned_url")[-1]["Params"]
    assert params["ResponseContentType"] == "image/png"
    assert params["ResponseContentDisposition"] == "inline"  # inline-safe, no filename: said explicitly

    stored("Text/Plain; charset=UTF-7")
    await disk.download_link("f")
    params = client.params("generate_presigned_url")[-1]["Params"]
    assert params["ResponseContentType"] == "text/plain"  # charset not on the allowlist is dropped

    stored("binary/octet-stream")
    await disk.download_link("f")
    assert client.params("generate_presigned_url")[-1]["Params"]["ResponseContentType"] == "application/octet-stream"

    stored("image/svg+xml")
    await disk.download_link("f")
    params = client.params("generate_presigned_url")[-1]["Params"]
    assert params["ResponseContentType"] == "application/octet-stream"
    assert params["ResponseContentDisposition"] == BARE_F

    await disk.download_link("f", filename="drawing é.svg")
    disposition = client.params("generate_presigned_url")[-1]["Params"]["ResponseContentDisposition"]
    assert disposition == "attachment; filename=\"drawing _.svg\"; filename*=UTF-8''drawing%20%C3%A9.svg"
    await disk.close()


async def test_s3_download_link_overrides_every_header_the_uploader_could_set(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.exists("warm")
    for stored in ("image/png", "text/html", "video/mp4"):
        fake[0].objects["f"] = {"ContentType": stored}
        await disk.download_link("f")
        params = fake[0].params("generate_presigned_url")[-1]["Params"]
        assert params["ResponseCacheControl"] == "private, no-store"
        assert params["ResponseContentEncoding"] == "identity"
        assert "ResponseContentDisposition" in params
    await disk.close()


async def test_s3_download_link_attachment_names_the_keys_basename(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.exists("warm")
    fake[0].objects["reports/Q1 é.html"] = {"ContentType": "text/html"}
    await disk.download_link("reports/Q1 é.html")
    params = fake[0].params("generate_presigned_url")[-1]["Params"]
    assert params["ResponseContentDisposition"] == "attachment; filename=\"Q1 _.html\"; filename*=UTF-8''Q1%20%C3%A9.html"
    await disk.close()


async def test_s3_download_link_for_a_file_not_there_yet_is_a_safe_default(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.exists("warm")
    fake[0].failures["head_object"] = _error("404", 404, "HeadObject")
    await disk.download_link("later.txt")
    params = fake[0].params("generate_presigned_url")[-1]["Params"]
    assert params["ResponseContentType"] == "application/octet-stream"
    assert params["ResponseContentDisposition"] == "attachment; filename=\"later.txt\"; filename*=UTF-8''later.txt"
    await disk.close()


async def test_s3_download_link_lifetime_filename_and_path_are_checked(fake: list[FakeClient]) -> None:
    disk = _disk()
    with pytest.raises(ValueError):
        await disk.download_link("a", expires_in=timedelta(days=7, seconds=1))
    with pytest.raises(ValueError):
        await disk.download_link("a", expires_in=timedelta(0))
    with pytest.raises(ValueError):
        await disk.download_link("a", filename="")
    with pytest.raises(ValueError):
        await disk.download_link("../a")
    await disk.download_link("a", expires_in=timedelta(days=7))
    assert fake[0].params("generate_presigned_url")[-1]["ExpiresIn"] == 7 * 86400
    await disk.close()


async def test_s3_upload_link_is_a_presigned_post_that_caps_the_size(fake: list[FakeClient]) -> None:
    disk = _disk()
    link = await disk.upload_link("up/a.png", expires_in=timedelta(minutes=10), content_type="image/png", max_bytes=1000)
    assert link.method == "POST" and link.url == "https://fake.example/my-bucket"
    assert link.headers == {}
    assert link.fields == {"Content-Type": "image/png", "key": "up/a.png", "policy": "p"}
    [sign] = fake[0].params("generate_presigned_post")
    assert sign["Bucket"] == "my-bucket" and sign["Key"] == "up/a.png" and sign["ExpiresIn"] == 600
    assert sign["Fields"] == {"Content-Type": "image/png"}
    assert sign["Conditions"] == [["content-length-range", 1, 1000], {"Content-Type": "image/png"}]
    assert 595 < (link.expires_at - datetime.now(UTC)).total_seconds() <= 600
    with pytest.raises(ValueError):
        await disk.upload_link("a", content_type="text/plain", max_bytes=0)
    with pytest.raises(ValueError):
        await disk.upload_link("a", content_type="text/plain", max_bytes=1, expires_in=timedelta(days=8))
    await disk.close()


async def test_s3_upload_link_signs_the_acl_when_one_is_set(fake: list[FakeClient]) -> None:
    disk = _disk(acl="private")
    link = await disk.upload_link("a.png", content_type="image/png", max_bytes=10)
    [sign] = fake[0].params("generate_presigned_post")
    assert sign["Fields"] == {"Content-Type": "image/png", "acl": "private"}
    assert {"acl": "private"} in sign["Conditions"]
    assert link.fields["acl"] == "private"
    put = _disk(acl="private", presigned_post=False)
    link = await put.upload_link("a.png", content_type="image/png", max_bytes=10, size=4)
    assert link.method == "PUT" and link.fields == {}
    assert link.headers == {"Content-Type": "image/png", "x-amz-acl": "private"}
    sign = fake[1].params("generate_presigned_url")[0]
    assert sign["operation"] == "put_object"
    assert sign["Params"] == {"Bucket": "my-bucket", "Key": "a.png", "ContentType": "image/png", "ContentLength": 4, "ACL": "private"}
    await disk.close()
    await put.close()


async def test_s3_put_upload_links_need_the_exact_size(fake: list[FakeClient]) -> None:
    disk = _disk(presigned_post=False)
    with pytest.raises(ValueError, match="size"):
        await disk.upload_link("a", content_type="text/plain", max_bytes=10)
    for size in (0, -1, 11):
        with pytest.raises(ValueError, match="size"):
            await disk.upload_link("a", content_type="text/plain", max_bytes=10, size=size)
    link = await disk.upload_link("a", content_type="text/plain", max_bytes=10, size=10)
    assert link.method == "PUT" and link.headers == {"Content-Type": "text/plain"} and link.fields == {}
    assert fake[0].params("generate_presigned_url")[0]["Params"] == {
        "Bucket": "my-bucket", "Key": "a", "ContentType": "text/plain", "ContentLength": 10,
    }
    await disk.close()


@pytest.mark.parametrize("acl", ["", "public read", "Private", "x" * 70, "private\r\n"])
def test_s3_acl_must_be_a_canned_acl(acl: str) -> None:
    with pytest.raises(ConfigurationError, match="acl"):
        S3Disk("s", bucket="b", acl=acl)


async def test_s3_client_settings(fake: list[FakeClient]) -> None:
    disk = _disk(region="auto", endpoint="https://acct.r2.cloudflarestorage.com", path_style=True, timeout=12.0)
    await disk.exists("x")
    settings = fake[0].settings  # type: ignore[attr-defined]
    assert settings["region"] == "auto" and settings["endpoint"] == "https://acct.r2.cloudflarestorage.com"
    assert settings["key"] == "AKIAEXAMPLEKEY" and settings["secret"] == "very-secret-value"
    assert settings["path_style"] is True and settings["timeout"] == 12.0
    await disk.close()


def test_s3_repr_and_errors_never_show_credentials() -> None:
    disk = S3Disk("s", bucket="b", key="AKIAEXAMPLEKEY", secret="very-secret-value", token="session-token-value")
    text = repr(disk) + str(vars(disk).keys())
    for secret in ("AKIAEXAMPLEKEY", "very-secret-value", "session-token-value"):
        assert secret not in repr(disk)
    assert "s" in text


def test_s3_configuration_is_checked_when_the_disk_is_built() -> None:
    with pytest.raises(ConfigurationError, match="bucket"):
        S3Disk("s", bucket="")
    with pytest.raises(ConfigurationError, match="key.*secret|secret.*key"):
        S3Disk("s", bucket="b", key="k")
    with pytest.raises(ConfigurationError, match="key.*secret|secret.*key"):
        S3Disk("s", bucket="b", secret="s")
    with pytest.raises(ConfigurationError, match="endpoint"):
        S3Disk("s", bucket="b", endpoint="http://storage.example.com")
    with pytest.raises(ConfigurationError, match="endpoint"):
        S3Disk("s", bucket="b", endpoint="ftp://x")
    S3Disk("s", bucket="b", endpoint="http://localhost:9000")
    S3Disk("s", bucket="b", endpoint="http://127.0.0.1:9000")
    S3Disk("s", bucket="b", endpoint="https://nyc3.digitaloceanspaces.com")


def test_missing_aiobotocore_names_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [n for n in sys.modules if n == "aiobotocore" or n.startswith("aiobotocore.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "aiobotocore", None)
    with pytest.raises(ConfigurationError) as info:
        S3Disk("s", bucket="b")
    assert str(info.value) == "the s3 disk needs bast[s3]: pip install 'bast[s3]'"


def test_bast_storage_imports_without_aiobotocore() -> None:
    code = (
        "import sys; sys.modules['aiobotocore'] = None; sys.modules['botocore'] = None\n"
        "import bast.storage, bast.storage.s3, bast.storage.local\n"
        "assert not [m for m in sys.modules if m.startswith('aiobotocore') and sys.modules[m]]\n"
    )
    result = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_s3_import_loads_no_mail_and_no_routes() -> None:
    code = (
        "import sys, bast.storage.s3\n"
        "bad = [m for m in sys.modules if m.startswith('bast.mail') or m == 'bast.storage.routes' or m == 'starlette']\n"
        "assert not bad, bad\n"
    )
    result = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_header_rules_and_endpoint_check_live_in_neutral_modules() -> None:
    from bast._net import is_safe_endpoint
    from bast.mail.transports.http import is_safe_endpoint as mail_one
    from bast.storage import headers, routes

    assert mail_one is is_safe_endpoint
    assert routes.response_content_type is headers.response_content_type
    assert routes.served_inline is headers.served_inline
    assert routes.attachment is headers.attachment
    assert headers.INLINE_TYPES and headers.CHARSETS


async def test_s3_close_waits_for_a_client_being_made(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[FakeClient] = []

    class SlowContext(FakeContext):
        async def __aenter__(self) -> FakeClient:
            await asyncio.sleep(0.05)
            return await super().__aenter__()

    def create_client(**settings: Any) -> SlowContext:
        client = FakeClient()
        made.append(client)
        return SlowContext(client)

    monkeypatch.setattr(s3_module, "_create_client", create_client)
    disk = _disk()
    using = asyncio.create_task(disk.exists("a"))
    await asyncio.sleep(0.01)
    await disk.close()  # while the client is being made
    await using
    assert made[0].exited  # not leaked: close waited, then closed it


def test_s3_client_per_event_loop(fake: list[FakeClient]) -> None:
    disk = _disk()

    async def use() -> None:
        await disk.exists("a")

    asyncio.run(use())
    asyncio.run(use())  # another loop: a new client, no "Event loop is closed"
    assert len(fake) == 2
    assert fake[0].loop is not fake[1].loop

    async def twice_then_close() -> None:
        await disk.exists("a")
        await disk.exists("b")
        await disk.close()
        await disk.close()

    asyncio.run(twice_then_close())
    assert len(fake) == 3  # one loop, one client
    assert fake[2].exited
    assert not fake[1].exited and not fake[0].exited  # their loops are gone: not awaited from here


def test_s3_close_from_another_loop_drops_the_client(fake: list[FakeClient]) -> None:
    disk = _disk()
    asyncio.run(disk.exists("a"))

    async def close() -> None:
        await disk.close()

    asyncio.run(close())
    assert not fake[0].exited


async def test_s3_use_after_close_is_a_clear_error(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.exists("a")
    await disk.close()
    for use in (
        lambda: disk.read("a"), lambda: disk.exists("a"), lambda: disk.put("a", b"x"),
        lambda: disk.download_link("a"), lambda: disk.upload_link("a", content_type="text/plain", max_bytes=1),
    ):
        with pytest.raises(RuntimeError, match="s3 disk 'spaces' has been closed"):
            await use()
    assert len(fake) == 1 and fake[0].exited  # no new client was made behind the caller's back
    await disk.close()  # still safe to call again


def test_s3_closed_stays_closed_on_another_loop(fake: list[FakeClient]) -> None:
    disk = _disk()
    asyncio.run(disk.close())
    with pytest.raises(RuntimeError, match="closed"):
        asyncio.run(disk.exists("a"))
    assert fake == []


async def test_s3_concurrent_first_use_makes_one_client(fake: list[FakeClient]) -> None:
    disk = _disk()
    await asyncio.gather(*(disk.exists(f"f{i}") for i in range(10)))
    assert len(fake) == 1
    await disk.close()


# Local signing: no network, no fake


def _query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query)


async def test_s3_default_credential_chain_when_no_keys(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAFROMENVIRONMENT")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "env-secret")
    disk = S3Disk("s", bucket="b", region="us-east-1", presigned_post=False)
    url = (await disk.upload_link("a.txt", content_type="text/plain", max_bytes=1, size=1)).url
    assert _query(url)["X-Amz-Credential"][0].startswith("AKIAFROMENVIRONMENT/")
    await disk.close()

    credentials = tmp_path / "credentials"
    credentials.write_text("[reports]\naws_access_key_id = AKIAFROMPROFILE\naws_secret_access_key = profile-secret\n")
    monkeypatch.delenv("AWS_ACCESS_KEY_ID")
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    profiled = S3Disk("s", bucket="b", region="us-east-1", profile="reports", presigned_post=False)
    assert _query((await profiled.upload_link("a.txt", content_type="text/plain", max_bytes=1, size=1)).url)["X-Amz-Credential"][0].startswith("AKIAFROMPROFILE/")
    await profiled.close()


async def test_s3_explicit_keys_win_over_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAFROMENVIRONMENT")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "env-secret")
    disk = S3Disk("s", bucket="b", region="us-east-1", key="AKIAEXPLICIT", secret="explicit-secret", token="tok", presigned_post=False)
    url = (await disk.upload_link("a.txt", content_type="text/plain", max_bytes=1, size=1)).url
    query = _query(url)
    assert query["X-Amz-Credential"][0].startswith("AKIAEXPLICIT/")
    assert query["X-Amz-Security-Token"] == ["tok"]
    assert "explicit-secret" not in url
    await disk.close()


async def test_digitalocean_spaces_endpoint() -> None:
    disk = S3Disk(
        "spaces", bucket="assets", region="nyc3", endpoint="https://nyc3.digitaloceanspaces.com", key="k", secret="s",
        presigned_post=False,
    )
    url = urlsplit((await disk.upload_link("reports/q1 2026.csv", content_type="text/csv", max_bytes=1, size=1)).url)
    assert url.netloc == "assets.nyc3.digitaloceanspaces.com"
    assert url.path == "/reports/q1%202026.csv"
    await disk.close()

    path_style = S3Disk(
        "spaces", bucket="assets", region="nyc3", endpoint="https://nyc3.digitaloceanspaces.com",
        key="k", secret="s", path_style=True,
    )
    url = urlsplit((await path_style.upload_link("a.txt", content_type="text/plain", max_bytes=1)).url)  # a POST: the bucket URL
    assert url.netloc == "nyc3.digitaloceanspaces.com" and url.path == "/assets"
    await path_style.close()


async def test_s3_presigned_urls_do_not_use_checksum_parameters() -> None:
    """Providers other than AWS (R2, Spaces, older S3-compatible servers) reject newer default checksums."""
    disk = S3Disk("s", bucket="b", region="us-east-1", key="k", secret="s", presigned_post=False)
    link = await disk.upload_link("a.txt", content_type="text/plain", max_bytes=10, size=10)
    query = _query(link.url)
    assert not [name for name in query if "checksum" in name.lower() or "sdk-checksum" in name.lower()]
    assert "content-type" in query["X-Amz-SignedHeaders"][0].lower()
    await disk.close()


def test_s3_timeout_must_be_positive() -> None:
    with pytest.raises(ConfigurationError, match="timeout"):
        S3Disk("s", bucket="b", timeout=0)


def test_s3_errors_quote_the_disk_name() -> None:
    cases = [
        lambda: S3Disk("m", bucket=""),
        lambda: S3Disk("m", bucket="b", key="k"),
        lambda: S3Disk("m", bucket="b", endpoint="http://storage.example.com"),
        lambda: S3Disk("m", bucket="b", timeout=0),
        lambda: S3Disk("m", bucket="b", acl="nope"),
    ]
    for make in cases:
        with pytest.raises(ConfigurationError) as info:
            make()
        assert "disk 'm'" in str(info.value)


async def test_s3_put_link_size_error_quotes_the_disk_name(fake: list[FakeClient]) -> None:
    disk = S3Disk("m", bucket="b", key="k", secret="s", presigned_post=False)
    with pytest.raises(ValueError, match="disk 'm'"):
        await disk.upload_link("a", content_type="text/plain", max_bytes=1)
    await disk.close()


@pytest.mark.parametrize("path", ["a.txt", "org-1/avatars/photo.png", "x/y z/€.bin"])
@pytest.mark.parametrize("acl", [None, "private"])
async def test_every_post_policy_names_the_exact_key(path: str, acl: str | None) -> None:
    import base64
    import json

    disk = S3Disk("s", bucket="b", region="us-east-1", key="k", secret="s", acl=acl)
    link = await disk.upload_link(path, content_type="text/plain", max_bytes=10)
    conditions = json.loads(base64.b64decode(link.fields["policy"]))["conditions"]
    assert {"key": path} in conditions
    assert not [c for c in conditions if isinstance(c, list) and c[0] == "starts-with"]
    assert link.fields["key"] == path
    await disk.close()


async def test_download_link_uses_the_public_endpoint(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.debug = True  # allow_http is honoured only in debug
    disk = S3Disk(
        "dev", bucket="assets", region="nyc3", endpoint="http://s3:8333", public_endpoint="http://localhost:8333",
        key="k", secret="s", path_style=True, allow_http=True,
    )

    async def head(key: str) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(disk, "_head", head)  # the server is not there: the link is signed locally
    assert (await disk.download_link("a.txt")).startswith("http://localhost:8333/assets/a.txt?")
    put = S3Disk(
        "dev", bucket="assets", region="nyc3", endpoint="http://s3:8333", public_endpoint="http://localhost:8333",
        key="k", secret="s", path_style=True, allow_http=True, presigned_post=False,
    )
    link = await put.upload_link("a.txt", content_type="text/plain", max_bytes=5, size=5)
    assert link.method == "PUT" and link.url.startswith("http://localhost:8333/assets/a.txt?")
    post = await disk.upload_link("a.txt", content_type="text/plain", max_bytes=5)
    assert post.method == "POST" and post.url == "http://localhost:8333/assets"
    await disk.close()
    await put.close()


async def test_without_a_public_endpoint_links_use_the_endpoint() -> None:
    disk = S3Disk("dev", bucket="assets", endpoint="http://localhost:8333", key="k", secret="s", path_style=True)
    post = await disk.upload_link("a.txt", content_type="text/plain", max_bytes=5)
    assert post.url == "http://localhost:8333/assets"
    await disk.close()


async def test_http_endpoints_to_another_host_need_allow_http() -> None:
    with pytest.raises(ConfigurationError, match="endpoint"):
        S3Disk("dev", bucket="b", endpoint="http://s3:8333")
    with pytest.raises(ConfigurationError, match="public_endpoint"):
        S3Disk("dev", bucket="b", endpoint="https://s3.example", public_endpoint="http://cdn.example")


@pytest.mark.parametrize("url", ["http://", "http:///x", "http://[bad", "ftp://s3:8333", "s3:8333"])
async def test_allow_http_still_needs_a_parseable_http_url_with_a_host(url: str) -> None:
    with pytest.raises(ConfigurationError, match="https URL"):
        S3Disk("dev", bucket="b", endpoint=url, allow_http=True)
    with pytest.raises(ConfigurationError, match="public_endpoint"):
        S3Disk("dev", bucket="b", endpoint="https://s3.example", public_endpoint=url, allow_http=True)


async def test_allow_http_is_ignored_without_debug() -> None:
    # The process settings (the `settings` fixture) have DEBUG off: a disk built directly cannot opt in.
    with pytest.raises(ConfigurationError, match="endpoint"):
        S3Disk("dev", bucket="b", endpoint="http://s3:8333", allow_http=True)
    with pytest.raises(ConfigurationError, match="public_endpoint"):
        S3Disk("dev", bucket="b", endpoint="https://s3.example", public_endpoint="http://cdn.example", allow_http=True)


# --- copy and versions -------------------------------------------------------------------------------


def _scratch(client: FakeClient) -> list[str]:
    return [params["Key"] for params in client.params("copy_object") if params["Key"].endswith(".bast-tmp")]


def _copies(client: FakeClient) -> list[dict[str, Any]]:
    return [params for params in client.params("copy_object") if not params["Key"].endswith(".bast-tmp")]


async def test_s3_copy_request_shape(fake: list[FakeClient]) -> None:
    disk = _disk(acl="private")
    copied = await disk.copy("in/a?versionId=9.txt", "kept/a.txt")
    assert copied == StoredFile(disk="spaces", path="kept/a.txt", size=5, content_type="text/plain")
    assert _copies(fake[0]) == [
        {
            "Bucket": "my-bucket",
            "Key": "kept/a.txt",
            "CopySource": {"Bucket": "my-bucket", "Key": "in/a?versionId=9.txt"},  # botocore escapes the key
            "CopySourceIfMatch": ETAG,
            "MetadataDirective": "REPLACE",  # none of the headers an uploader stored
            "ContentType": "text/plain",
        }
    ]
    assert "get_object" not in fake[0].names() and "put_object" not in fake[0].names()
    await disk.close()


async def test_s3_copy_keeps_the_type_the_object_has(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.put("warm", b"x")
    fake[0].objects["none"] = {"ContentType": None}
    fake[0].objects["odd"] = {"ContentType": 'text/plain; charset="utf-8"'}  # stored by another tool
    assert (await disk.copy("none", "a")).content_type is None
    assert (await disk.copy("odd", "b")).content_type == 'text/plain; charset="utf-8"'
    assert (await disk.copy("odd", "c", content_type="text/csv")).content_type == "text/csv"
    assert [copy["ContentType"] for copy in _copies(fake[0])] == [
        "binary/octet-stream", 'text/plain; charset="utf-8"', "text/csv"
    ]
    await disk.close()


@pytest.mark.parametrize(
    "changed", [{"ETag": '"other"'}, {"LastModified": MODIFIED + timedelta(seconds=1)}, {"ContentType": "text/html"}]
)
async def test_s3_a_version_covers_the_etag_the_time_and_the_type(fake: list[FakeClient], changed: dict[str, Any]) -> None:
    disk = _disk()
    version = (await disk.info("a.txt")).version
    assert await disk.read("a.txt", version=version)
    assert [chunk async for chunk in disk.stream("a.txt", version=version)]
    await disk.copy("a.txt", "b.txt", version=version)
    client = fake[0]
    client.objects["a.txt"] = changed
    client.calls.clear()
    with pytest.raises(FileChanged, match="a.txt"):
        await disk.copy("a.txt", "b.txt", version=version)
    assert client.names() == ["head_object"]
    with pytest.raises(FileChanged, match="a.txt"):
        await disk.read("a.txt", version=version)
    assert client.body is not None and client.body.closed
    with pytest.raises(FileChanged, match="a.txt"):
        async for _ in disk.stream("a.txt", version=version):
            raise AssertionError("a changed file gave out bytes")
    assert client.body.closed
    await disk.close()


async def test_s3_a_source_replaced_after_the_head_is_file_changed(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.copy("a.txt", "warm.txt")
    fake[0].failures["copy_object"] = _error("PreconditionFailed", 412, "CopyObject")
    version = (await disk.info("a.txt")).version
    fake[0].calls.clear()
    with pytest.raises(FileChanged) as caught:
        await disk.copy("a.txt", "b.txt", version=version)
    assert fake[0].names() == ["head_object", "copy_object"]  # a pinned copy is not tried again
    assert caught.value.filename == "a.txt" and "secret-bucket" not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    await disk.close()


async def test_s3_an_object_without_an_etag_or_a_time_cannot_be_versioned(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.put("warm", b"x")
    for missing in ({"ETag": None}, {"LastModified": None}):
        fake[0].objects["a.txt"] = missing
        for call in (disk.info("a.txt"), disk.copy("a.txt", "b.txt"), disk.read("a.txt", version="v")):
            with pytest.raises(OSError, match="ETag") as caught:
                await call
            assert caught.value.errno == errno.ENOTSUP
        assert await disk.read("a.txt")  # not asked for a version
    assert fake[0].params("copy_object") == []
    await disk.close()


async def test_s3_copy_over_the_single_copy_limit_is_refused(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.put("warm", b"x")
    limit = 5 * 1024**3
    fake[0].objects["fits"] = {"ContentLength": limit}
    fake[0].objects["big"] = {"ContentLength": limit + 1}
    assert (await disk.copy("fits", "a")).size == limit
    with pytest.raises(ValueError, match="5 GB"):
        await disk.copy("big", "b")
    assert [copy["Key"] for copy in _copies(fake[0])] == ["a"]
    await disk.close()


async def test_s3_the_condition_is_tried_once_per_disk_before_the_first_copy(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.copy("a.txt", "org-1/kept/b.txt")
    await disk.copy("a.txt", "c.txt")
    first, *rest = fake[0].params("copy_object")
    assert first["Key"].startswith("org-1/") and first["Key"].endswith(".bast-tmp")
    assert first["CopySourceIfMatch"] != ETAG
    assert [copy["Key"] for copy in rest] == ["org-1/kept/b.txt", "c.txt"]
    assert "delete_object" not in fake[0].names()  # refused, so nothing was written
    await disk.close()


async def test_s3_a_server_that_ignores_the_condition_gets_no_copy(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.put("warm", b"x")
    client = fake[0]
    client.checks_conditions = False
    for _ in range(2):
        with pytest.raises(OSError, match="does not check conditions") as caught:
            await disk.copy("a.txt", "b.txt")
        assert caught.value.errno == errno.ENOTSUP and not isinstance(caught.value, FileChanged)
        assert ".bast-tmp" not in str(caught.value)
    assert _copies(client) == []
    assert len(_scratch(client)) == 1  # the answer is remembered
    assert [params["Key"] for params in client.params("delete_object")] == _scratch(client)
    await disk.close()


async def test_s3_a_scratch_file_that_cannot_be_deleted_is_named(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.put("warm", b"x")
    fake[0].checks_conditions = False
    fake[0].failures["delete_object"] = _error("AccessDenied", 403, "DeleteObject")
    with pytest.raises(OSError, match="does not check conditions") as caught:
        await disk.copy("a.txt", "b.txt")
    assert not isinstance(caught.value, PermissionError)
    assert _scratch(fake[0])[0] in str(caught.value)
    assert _copies(fake[0]) == []
    await disk.close()


@pytest.mark.parametrize(
    "failure", [_error("InternalError", 500), _error("SlowDown", 503), ConnectTimeoutError(endpoint_url="https://x")]
)
async def test_s3_an_unclear_answer_about_conditions_is_not_remembered(
    fake: list[FakeClient], failure: BaseException
) -> None:
    disk = _disk()
    await disk.put("warm", b"x")
    client = fake[0]
    client.failures["copy_object"] = failure
    with pytest.raises(OSError):
        await disk.copy("a.txt", "b.txt")
    assert _copies(client) == []
    del client.failures["copy_object"]
    await disk.copy("a.txt", "b.txt")
    assert len(_scratch(client)) == 2 and len(_copies(client)) == 1  # asked again, then copied
    await disk.close()


async def test_s3_a_server_without_copy_is_a_clear_error(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.put("warm", b"x")
    fake[0].failures["copy_object"] = _error("NotImplemented", 501, "CopyObject")
    with pytest.raises(OSError, match="does not support") as caught:
        await disk.copy("a.txt", "b.txt")
    assert caught.value.errno == errno.ENOTSUP
    assert "put_object" not in fake[0].names()[1:] and "get_object" not in fake[0].names()  # no fallback
    await disk.close()


async def test_s3_the_scratch_key_of_a_long_target_is_a_valid_key_beside_it(fake: list[FakeClient]) -> None:
    disk = _disk()
    target = "org-1/" + "é" * 509  # 1024 bytes
    await disk.copy("a.txt", target)
    scratch = _scratch(fake[0])[0]
    assert scratch.startswith("org-1/é") and len(scratch.encode()) <= 1024
    await disk.close()


async def test_s3_an_error_inside_a_200_answer_is_a_failed_copy() -> None:
    """S3 may answer 200 and put the error in the body: through the real client, that must raise."""
    seen: list[str] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode()
                method, target = head.split(" ")[:2]
                seen.append(f"{method} {target}")
                status, body = "200 OK", b""
                extra = f"ETag: {ETAG}\r\nLast-Modified: Fri, 02 Jan 2026 03:04:05 GMT\r\nContent-Length: 5\r\n"
                if method == "PUT":
                    if target.endswith(".bast-tmp"):
                        status, code = "412 Precondition Failed", "PreconditionFailed"
                    else:
                        code = "InternalError"
                    body = f"<?xml version='1.0'?><Error><Code>{code}</Code><Message>m</Message></Error>".encode()
                    extra = f"Content-Type: application/xml\r\nContent-Length: {len(body)}\r\n"
                writer.write(f"HTTP/1.1 {status}\r\n{extra}\r\n".encode() + body)
                await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    disk = S3Disk(
        "s3", bucket="b", region="us-east-1", key="k", secret="s", endpoint=f"http://127.0.0.1:{port}", path_style=True
    )
    try:
        with pytest.raises(OSError, match="InternalError"):
            await disk.copy("a.txt", "b.txt")
        assert "PUT /b/b.txt" in seen
    finally:
        await disk.close()
        server.close()


async def test_s3_a_copy_without_a_version_takes_the_file_that_replaced_the_source(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.copy("a.txt", "warm.txt")
    client = fake[0]
    client.calls.clear()
    real = client.copy_object
    refusals = 2

    async def replaced(**params: Any) -> dict[str, Any]:
        nonlocal refusals
        client.objects["a.txt"] = {"ContentType": f"text/x{refusals}"}
        if refusals:
            refusals -= 1
            client._record("copy_object", **params)
            raise _error("PreconditionFailed", 412, "CopyObject")
        return await real(**params)

    client.copy_object = replaced  # type: ignore[method-assign]
    assert (await disk.copy("a.txt", "b.txt")).content_type == "text/x1"
    assert client.names() == ["head_object", "copy_object"] * 3
    assert _copies(client)[-1]["ContentType"] == "text/x1"  # what the last HEAD said

    client.failures["copy_object"] = _error("PreconditionFailed", 412, "CopyObject")
    refusals = 0
    client.calls.clear()
    with pytest.raises(FileChanged):
        await disk.copy("a.txt", "b.txt")
    assert len(_copies(client)) == 5  # not for ever
    await disk.close()


async def test_s3_the_version_is_checked_just_before_the_first_copy_too(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.copy("a.txt", "b.txt")
    assert fake[0].names() == ["head_object", "copy_object", "head_object", "copy_object"]
    await disk.close()


async def test_s3_the_version_is_checked_on_the_answer_with_the_bytes(fake: list[FakeClient]) -> None:
    disk = _disk()
    version = (await disk.info("a.txt")).version
    client = fake[0]
    real = client.get_object

    async def swapped(**params: Any) -> dict[str, Any]:  # HEAD still gives the old one
        return {**await real(**params), "ETag": '"other"'}

    client.get_object = swapped  # type: ignore[method-assign]
    with pytest.raises(FileChanged):
        await disk.read("a.txt", version=version)
    with pytest.raises(FileChanged):
        await disk.stream("a.txt", version=version).__anext__()
    await disk.close()


async def test_s3_a_read_that_breaks_off_is_an_oserror_naming_the_path(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.put("warm", b"x")
    client = fake[0]
    real = client.get_object

    async def broken(**params: Any) -> dict[str, Any]:
        answer = await real(**params)
        answer["Body"].fail_after = 0
        return answer

    client.get_object = broken  # type: ignore[method-assign]
    with pytest.raises(OSError, match="a.txt") as caught:
        await disk.read("a.txt")
    assert "secret.example" not in str(caught.value) and client.body is not None and client.body.closed
    await disk.close()


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (_error("PreconditionFailed", 400), errno.ESTALE), (_error("412", 412), errno.ESTALE),
        (_error("NotImplemented", 400), errno.ENOTSUP), (_error("Unknown", 501), errno.ENOTSUP),
    ],
)
async def test_s3_a_code_or_a_status_alone_is_understood(
    fake: list[FakeClient], failure: ClientError, expected: int
) -> None:
    disk = _disk()
    version = (await disk.info("a.txt")).version
    await disk.copy("a.txt", "warm.txt")
    fake[0].failures["copy_object"] = failure
    with pytest.raises(OSError) as caught:
        await disk.copy("a.txt", "b.txt", version=version)
    assert caught.value.errno == expected
    await disk.close()


async def test_s3_copy_checks_the_content_type_before_any_request(fake: list[FakeClient]) -> None:
    disk = _disk()
    with pytest.raises(ValueError):
        await disk.copy("a", "b", content_type="text/html,image/png")
    assert not fake or fake[0].calls == []
    await disk.close()


@pytest.mark.parametrize("warm", [True, False])
async def test_s3_a_refused_write_names_the_target_and_a_missing_source_the_source(
    fake: list[FakeClient], warm: bool
) -> None:
    disk = _disk()
    await (disk.copy("a.txt", "warm.txt") if warm else disk.put("warm", b"x"))
    fake[0].failures["copy_object"] = _error("AccessDenied", 403, "CopyObject")
    with pytest.raises(PermissionError) as denied:
        await disk.copy("in.txt", "locked.txt")
    assert denied.value.filename == "locked.txt"
    fake[0].failures["copy_object"] = _error("NoSuchKey", 404, "CopyObject")
    with pytest.raises(FileNotFoundError) as missing:
        await disk.copy("in.txt", "locked.txt")
    assert missing.value.filename == "in.txt"
    await disk.close()


async def test_s3_a_scratch_file_is_removed_when_the_answer_is_lost(
    fake: list[FakeClient], caplog: pytest.LogCaptureFixture
) -> None:
    """The server may have made the copy although the call timed out or was cancelled."""
    disk = _disk()
    await disk.put("warm", b"x")
    client = fake[0]
    client.failures["copy_object"] = ConnectTimeoutError(endpoint_url="https://x")
    with pytest.raises(OSError):
        await disk.copy("a.txt", "b.txt")
    client.failures["copy_object"] = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await disk.copy("a.txt", "b.txt")
    assert [params["Key"] for params in client.params("delete_object")] == _scratch(client)
    assert len(_scratch(client)) == 2 and not caplog.records

    client.failures["delete_object"] = _error("AccessDenied", 403, "DeleteObject")
    with pytest.raises(asyncio.CancelledError):
        await disk.copy("a.txt", "b.txt")
    assert _scratch(client)[-1] in caplog.text
    await disk.close()


@pytest.mark.parametrize("failure", [_error("AccessDenied", 403, "CopyObject"), _error("NoSuchKey", 404, "CopyObject")])
async def test_s3_a_refused_scratch_copy_leaves_nothing_to_delete(fake: list[FakeClient], failure: ClientError) -> None:
    disk = _disk()
    await disk.put("warm", b"x")
    fake[0].failures["copy_object"] = failure
    with pytest.raises(OSError):
        await disk.copy("a.txt", "b.txt")
    assert len(_scratch(fake[0])) == 1 and fake[0].params("delete_object") == []
    await disk.close()


@pytest.mark.parametrize("how", ["hangs", "fails", "cancelled"])
async def test_s3_a_cancelled_copy_ends_as_cancelled_whatever_its_clean_up_does(
    fake: list[FakeClient], caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    monkeypatch.setattr(s3_module, "SCRATCH_DELETE_TIMEOUT", 0.05)
    disk = _disk()
    await disk.put("warm", b"x")
    client = fake[0]

    async def delete(**params: Any) -> None:
        if how == "hangs":
            await asyncio.sleep(5)
        raise RuntimeError("the disk has been closed") if how == "fails" else asyncio.CancelledError()

    client.delete_object = delete  # type: ignore[method-assign, assignment]
    client.failures["copy_object"] = asyncio.CancelledError()
    started = asyncio.get_running_loop().time()
    with pytest.raises(asyncio.CancelledError):
        await disk.copy("a.txt", "b.txt")
    assert asyncio.get_running_loop().time() - started < 3
    assert _scratch(client)[0] in caplog.text
    await disk.close()


async def test_s3_a_content_type_that_is_not_text_still_has_a_version(fake: list[FakeClient]) -> None:
    disk = _disk()
    await disk.put("warm", b"x")
    fake[0].objects["odd"] = {"ContentType": "text/\udcff"}
    assert (await disk.info("odd")).version != (await disk.info("warm")).version
    await disk.close()
