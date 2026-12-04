"""The S3 disk against a real S3-compatible service (MinIO). Skipped unless `TEST_S3_URL` is set:

    TEST_S3_URL=http://ACCESS_KEY:SECRET_KEY@localhost:9000

Each test gets its own new bucket, deleted afterwards.
"""

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from botocore.session import get_session

from bast.storage.base import Disk
from bast.storage.disks import DiskView
from bast.storage.s3 import S3Disk
from bast.storage.testing import DiskContract

URL = os.environ.get("TEST_S3_URL")

pytestmark = [
    pytest.mark.s3,
    pytest.mark.skipif(not URL, reason="TEST_S3_URL is not set"),
]


def _settings() -> dict[str, Any]:
    assert URL
    parts = urlsplit(URL)
    return {
        "endpoint": f"{parts.scheme}://{parts.hostname}:{parts.port}",
        "key": parts.username,
        "secret": parts.password,
        "region": "us-east-1",
        "path_style": True,
    }


def _raw_client() -> Any:
    settings = _settings()
    return get_session().create_client(
        "s3",
        region_name=settings["region"],
        endpoint_url=settings["endpoint"],
        aws_access_key_id=settings["key"],
        aws_secret_access_key=settings["secret"],
    )


@pytest.fixture
def make_bucket() -> Iterator[Any]:
    """A function creating a new empty bucket; every bucket made is emptied and deleted afterwards."""
    client = _raw_client()
    made: list[str] = []

    def make() -> str:
        name = f"bast-test-{uuid.uuid4().hex[:16]}"
        client.create_bucket(Bucket=name)
        made.append(name)
        return name

    yield make
    for name in made:
        listing = client.list_objects_v2(Bucket=name)
        for item in listing.get("Contents", []):
            client.delete_object(Bucket=name, Key=item["Key"])
        for upload in client.list_multipart_uploads(Bucket=name).get("Uploads", []):
            client.abort_multipart_upload(Bucket=name, Key=upload["Key"], UploadId=upload["UploadId"])
        client.delete_bucket(Bucket=name)
    client.close()


class TestS3DiskMinio(DiskContract):
    @pytest.fixture(autouse=True)
    def _bucket(self, make_bucket: Any) -> None:
        self.make_bucket = make_bucket

    def make_disk(self) -> Disk:
        return S3Disk("minio", bucket=self.make_bucket(), **_settings())


class TestDiskViewMinio(DiskContract):
    """An organization's view over the S3 disk passes the same suite."""

    @pytest.fixture(autouse=True)
    async def _bucket(self, make_bucket: Any) -> AsyncIterator[None]:
        self.make_bucket = make_bucket
        self.drivers: list[S3Disk] = []
        yield
        for driver in self.drivers:  # a view's close() leaves its disk open
            await driver.close()

    def make_disk(self) -> Disk:
        driver = S3Disk("minio", bucket=self.make_bucket(), **_settings())
        self.drivers.append(driver)
        return DiskView(driver).for_organization(3)


@pytest.fixture
def bucket(make_bucket: Any) -> str:
    return make_bucket()


async def test_s3_multipart_against_minio_leaves_no_orphans(bucket: str) -> None:
    disk = S3Disk("minio", bucket=bucket, **_settings())
    block = b"y" * (1024 * 1024)

    async def source(fail: bool) -> AsyncIterator[bytes]:
        for index in range(20):
            if fail and index == 14:
                raise RuntimeError("source broke")
            yield block

    try:
        stored = await disk.put("big.bin", source(False), content_type="application/octet-stream")
        assert stored.size == 20 * 1024 * 1024
        assert await disk.size("big.bin") == 20 * 1024 * 1024
        with pytest.raises(RuntimeError, match="source broke"):
            await disk.put("big.bin", source(True))
        assert await disk.size("big.bin") == 20 * 1024 * 1024  # the old object survived
        with pytest.raises(RuntimeError, match="source broke"):
            await disk.put("other.bin", source(True))
        assert not await disk.exists("other.bin")
    finally:
        await disk.close()
    client = _raw_client()
    assert client.list_multipart_uploads(Bucket=bucket).get("Uploads", []) == []
    client.close()


async def test_s3_presigned_download_forces_headers_against_minio(bucket: str) -> None:
    disk = S3Disk("minio", bucket=bucket, **_settings())
    try:
        await disk.put("page.html", b"<script>alert(1)</script>", content_type="text/html")
        await disk.put("pic.png", b"\x89PNG-ish", content_type="image/png")
        async with httpx.AsyncClient() as http:
            html = await http.get(await disk.download_link("page.html"))
            assert html.status_code == 200 and html.content == b"<script>alert(1)</script>"
            assert html.headers["content-type"] == "application/octet-stream"
            assert html.headers["content-disposition"] == "attachment; filename=\"page.html\"; filename*=UTF-8''page.html"

            named = await http.get(await disk.download_link("page.html", filename="Q1 report é.html"))
            assert named.headers["content-disposition"] == (
                "attachment; filename=\"Q1 report _.html\"; filename*=UTF-8''Q1%20report%20%C3%A9.html"
            )

            png = await http.get(await disk.download_link("pic.png"))
            assert png.headers["content-type"] == "image/png"
            assert png.headers["content-disposition"] == "inline"

            tampered = (await disk.download_link("pic.png")).replace("pic.png", "page.html")
            assert (await http.get(tampered)).status_code == 403
    finally:
        await disk.close()


async def test_s3_download_ignores_headers_the_uploader_chose(bucket: str) -> None:
    disk = S3Disk("minio", bucket=bucket, **_settings())
    try:
        link = await disk.upload_link("u/pic.png", content_type="image/png", max_bytes=100)
        evil = {
            "Content-Disposition": 'attachment; filename="evil.html"',
            "Cache-Control": "public, max-age=31536000",
            "Content-Encoding": "gzip",
        }
        async with httpx.AsyncClient() as http:
            put = await http.put(link.url, content=b"pixels", headers={**link.headers, **evil})
            assert put.status_code == 200, put.text
            got = await http.get(await disk.download_link("u/pic.png"), headers={"Accept-Encoding": "identity"})
            assert got.content == b"pixels"
            assert got.headers["content-disposition"] == "inline"
            assert got.headers["cache-control"] == "private, no-store"
            assert "content-encoding" not in got.headers or got.headers["content-encoding"] == "identity"
            named = await http.get(await disk.download_link("u/pic.png", filename="mine.png"))
            assert named.headers["content-disposition"].startswith('attachment; filename="mine.png"')
    finally:
        await disk.close()


async def test_s3_presigned_upload_uploads_with_the_signed_content_type(bucket: str) -> None:
    disk = S3Disk("minio", bucket=bucket, **_settings())
    try:
        link = await disk.upload_link("in/photo.png", content_type="image/png", max_bytes=1000)
        async with httpx.AsyncClient() as http:
            response = await http.put(link.url, content=b"pixels", headers=dict(link.headers))
            assert response.status_code == 200, response.text
            wrong = await http.put(link.url, content=b"pixels", headers={"Content-Type": "text/html"})
            assert wrong.status_code == 403
        info = await disk.info("in/photo.png")
        assert info.size == 6 and info.content_type == "image/png"
    finally:
        await disk.close()


async def test_s3_presigned_links_expire(bucket: str) -> None:
    disk = S3Disk("minio", bucket=bucket, **_settings())
    try:
        await disk.put("short.txt", b"soon gone", content_type="text/plain")
        download = await disk.download_link("short.txt", expires_in=timedelta(seconds=2))
        upload = await disk.upload_link("short-up.txt", expires_in=timedelta(seconds=2), content_type="text/plain", max_bytes=10)
        async with httpx.AsyncClient() as http:
            assert (await http.get(download)).status_code == 200
            await asyncio.sleep(3.2)
            assert (await http.get(download)).status_code == 403
            assert (await http.put(upload.url, content=b"x", headers=dict(upload.headers))).status_code == 403
        assert not await disk.exists("short-up.txt")
    finally:
        await disk.close()


async def test_s3_wrong_credentials_are_a_permission_error_without_secrets(bucket: str) -> None:
    settings = {**_settings(), "secret": "not-the-secret"}
    disk = S3Disk("minio", bucket=bucket, **settings)
    try:
        with pytest.raises(PermissionError) as info:
            await disk.read("a.txt")
        text = str(info.value)
        assert "a.txt" in text and "not-the-secret" not in text and bucket not in text
    finally:
        await disk.close()


async def test_s3_missing_bucket_is_an_oserror_naming_the_path() -> None:
    disk = S3Disk("minio", bucket="bast-no-such-bucket-xyz", **_settings())
    try:
        with pytest.raises(OSError) as info:
            await disk.put("a.txt", b"x")
        assert "a.txt" in str(info.value) and "bast-no-such-bucket-xyz" not in str(info.value)
    finally:
        await disk.close()


async def test_s3_unreachable_endpoint_is_an_oserror() -> None:
    settings = {**_settings(), "endpoint": "http://127.0.0.1:1", "timeout": 2.0}
    disk = S3Disk("minio", bucket="b", **settings)
    try:
        with pytest.raises(OSError) as info:
            await disk.read("a.txt")
        assert "a.txt" in str(info.value) and "127.0.0.1" not in str(info.value)
    finally:
        await disk.close()
