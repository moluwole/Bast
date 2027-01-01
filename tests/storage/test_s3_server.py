"""The S3 disk against a real S3-compatible server (SeaweedFS in CI; `scripts/test-s3 start`
runs the same one). Skipped unless `TEST_S3_URL` is set. Set it with:

    eval "$(scripts/test-s3 start)"

(or by hand, as `http://KEY:SECRET@127.0.0.1:PORT`).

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

from bast.storage.base import Disk, FileChanged, UploadLink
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


class TestS3DiskServer(DiskContract):
    @pytest.fixture(autouse=True)
    def _bucket(self, make_bucket: Any) -> None:
        self.make_bucket = make_bucket

    def make_disk(self) -> Disk:
        return S3Disk("s3", bucket=self.make_bucket(), **_settings())


class TestS3DiskPutLinksServer(DiskContract):
    """The S3 disk with `presigned_post=False` (what R2 needs) passes the suite too."""

    @pytest.fixture(autouse=True)
    def _bucket(self, make_bucket: Any) -> None:
        self.make_bucket = make_bucket

    def make_disk(self) -> Disk:
        return S3Disk("s3", bucket=self.make_bucket(), presigned_post=False, **_settings())


class TestDiskViewServer(DiskContract):
    """An organization's view over the S3 disk passes the same suite."""

    @pytest.fixture(autouse=True)
    async def _bucket(self, make_bucket: Any) -> AsyncIterator[None]:
        self.make_bucket = make_bucket
        self.drivers: list[S3Disk] = []
        yield
        for driver in self.drivers:  # a view's close() leaves its disk open
            await driver.close()

    def make_disk(self) -> Disk:
        driver = S3Disk("s3", bucket=self.make_bucket(), **_settings())
        self.drivers.append(driver)
        return DiskView(driver).for_organization(3)


@pytest.fixture
def bucket(make_bucket: Any) -> str:
    return make_bucket()


async def _post(http: httpx.AsyncClient, link: UploadLink, body: bytes, **changed: str) -> httpx.Response:
    """Upload through a POST link as a browser form does: the link's fields, then the file last."""
    return await http.post(link.url, data={**link.fields, **changed}, files={"file": ("upload", body)})


async def test_s3_multipart_leaves_no_orphans(bucket: str) -> None:
    disk = S3Disk("s3", bucket=bucket, **_settings())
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


async def test_s3_presigned_download_forces_headers(bucket: str) -> None:
    disk = S3Disk("s3", bucket=bucket, **_settings())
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
    disk = S3Disk("s3", bucket=bucket, presigned_post=False, **_settings())
    try:
        link = await disk.upload_link("u/pic.png", content_type="image/png", max_bytes=100, size=6)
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


async def test_s3_post_upload_link_enforces_size_type_and_key(bucket: str) -> None:
    disk = S3Disk("s3", bucket=bucket, **_settings())
    try:
        link = await disk.upload_link("in/photo.png", content_type="image/png", max_bytes=10)
        assert link.method == "POST" and link.headers == {}
        async with httpx.AsyncClient() as http:
            too_big = await _post(http, link, b"x" * 11)
            assert too_big.status_code == 400 and "EntityTooLarge" in too_big.text
            assert not await disk.exists("in/photo.png")
            assert (await _post(http, link, b"")).status_code == 400  # at least one byte
            assert (await _post(http, link, b"pixels", **{"Content-Type": "text/html"})).status_code == 403
            assert (await _post(http, link, b"pixels", key="in/other.png")).status_code == 403
            assert (await _post(http, link, b"pixels", acl="public-read")).status_code == 403  # a field the policy lacks
            assert not await disk.exists("in/other.png")
            right = await _post(http, link, b"x" * 10)
            assert right.status_code in (200, 201, 204), right.text
        info = await disk.info("in/photo.png")
        assert info.size == 10 and info.content_type == "image/png"
    finally:
        await disk.close()


async def test_s3_post_upload_link_with_an_acl_refuses_another(bucket: str) -> None:
    disk = S3Disk("s3", bucket=bucket, acl="private", **_settings())
    try:
        link = await disk.upload_link("a.txt", content_type="text/plain", max_bytes=10)
        assert link.fields["acl"] == "private"
        async with httpx.AsyncClient() as http:
            assert (await _post(http, link, b"x", acl="public-read")).status_code == 403
            assert (await _post(http, link, b"x")).status_code in (200, 201, 204)
    finally:
        await disk.close()


async def test_s3_put_upload_link_signs_size_type_and_acl(bucket: str) -> None:
    disk = S3Disk("s3", bucket=bucket, acl="private", presigned_post=False, **_settings())
    try:
        link = await disk.upload_link("in/photo.png", content_type="image/png", max_bytes=1000, size=6)
        assert link.method == "PUT" and link.headers == {"Content-Type": "image/png", "x-amz-acl": "private"}
        async with httpx.AsyncClient() as http:
            headers = dict(link.headers)
            assert (await http.put(link.url, content=b"pixels", headers={**headers, "x-amz-acl": "public-read"})).status_code == 403
            assert (await http.put(link.url, content=b"pixels", headers={"Content-Type": "image/png"})).status_code in (400, 403)
            assert (await http.put(link.url, content=b"pixels", headers={**headers, "Content-Type": "text/html"})).status_code == 403
            assert (await http.put(link.url, content=b"pixels!", headers=headers)).status_code == 403  # not the signed size
            assert not await disk.exists("in/photo.png")
            response = await http.put(link.url, content=b"pixels", headers=headers)
            assert response.status_code == 200, response.text
        info = await disk.info("in/photo.png")
        assert info.size == 6 and info.content_type == "image/png"
    finally:
        await disk.close()


async def test_s3_presigned_links_expire(bucket: str) -> None:
    disk = S3Disk("s3", bucket=bucket, **_settings())
    try:
        await disk.put("short.txt", b"soon gone", content_type="text/plain")
        download = await disk.download_link("short.txt", expires_in=timedelta(seconds=2))
        upload = await disk.upload_link("short-up.txt", expires_in=timedelta(seconds=2), content_type="text/plain", max_bytes=10)
        assert upload.method == "POST"
        async with httpx.AsyncClient() as http:
            assert (await http.get(download)).status_code == 200
            await asyncio.sleep(3.2)
            assert (await http.get(download)).status_code == 403
            assert (await _post(http, upload, b"x")).status_code == 403
        assert not await disk.exists("short-up.txt")
    finally:
        await disk.close()


async def test_s3_wrong_credentials_are_a_permission_error_without_secrets(bucket: str) -> None:
    settings = {**_settings(), "secret": "not-the-secret"}
    disk = S3Disk("s3", bucket=bucket, **settings)
    try:
        with pytest.raises(PermissionError) as info:
            await disk.read("a.txt")
        text = str(info.value)
        assert "a.txt" in text and "not-the-secret" not in text and bucket not in text
    finally:
        await disk.close()


async def test_s3_missing_bucket_is_an_oserror_naming_the_path() -> None:
    disk = S3Disk("s3", bucket="bast-no-such-bucket-xyz", **_settings())
    try:
        with pytest.raises(OSError) as info:
            await disk.put("a.txt", b"x")
        # The code in the message is the provider's own: a wrong secret would say SignatureDoesNotMatch
        # (and raise PermissionError), so this proves the failure is the missing bucket.
        assert not isinstance(info.value, PermissionError)
        assert "NoSuchBucket" in str(info.value)
        assert "a.txt" in str(info.value) and "bast-no-such-bucket-xyz" not in str(info.value)
    finally:
        await disk.close()


async def test_s3_unreachable_endpoint_is_an_oserror() -> None:
    settings = {**_settings(), "endpoint": "http://127.0.0.1:1", "timeout": 2.0}
    disk = S3Disk("s3", bucket="b", **settings)
    try:
        with pytest.raises(OSError) as info:
            await disk.read("a.txt")
        assert "a.txt" in str(info.value) and "127.0.0.1" not in str(info.value)
    finally:
        await disk.close()


async def test_the_settings_spaces_disk_against_the_server(bucket: str, tmp_path: Any) -> None:
    """STORAGE_DISK=spaces pointed at the server with SPACES_PATH_STYLE, as docs/features/storage.md shows."""
    from bast.settings import Settings
    from bast.storage.disks import build_disks

    settings = _settings()
    built = build_disks(
        Settings(
            storage_disk="spaces", storage_root=str(tmp_path), app_url="https://shop.example.com",
            spaces_key=settings["key"], spaces_secret=settings["secret"], spaces_region="us-east-1",
            spaces_bucket=bucket, spaces_endpoint=settings["endpoint"], spaces_path_style=True,
        ),
        None,
        key=b"k" * 32,
    )
    spaces = built.get()
    try:
        await spaces.put("a.txt", b"hello", content_type="text/plain")
        assert await spaces.read("a.txt") == b"hello"
        link = await spaces.upload_link("b.txt", content_type="text/plain", max_bytes=5)
        assert link.fields["acl"] == "private"
        async with httpx.AsyncClient() as http:
            assert (await _post(http, link, b"hi")).status_code in (200, 201, 204)
            assert (await _post(http, link, b"hi", acl="public-read")).status_code == 403
        assert await spaces.read("b.txt") == b"hi"
    finally:
        await built.close()


async def test_a_view_post_link_cannot_reach_another_key_under_its_prefix(bucket: str) -> None:
    driver = S3Disk("s3", bucket=bucket, **_settings())
    view = DiskView(driver).for_organization(1)
    try:
        link = await view.upload_link("avatars/me.txt", content_type="text/plain", max_bytes=10)
        async with httpx.AsyncClient() as http:
            for other in ("org-1/avatars/other-user.txt", "org-2/secret.txt", "org-1/avatars/me.txt.x"):
                assert (await _post(http, link, b"x", key=other)).status_code == 403
        assert not await driver.exists("org-1/avatars/other-user.txt")
        assert not await driver.exists("org-2/secret.txt")
    finally:
        await driver.close()


async def test_a_link_signed_for_the_public_endpoint_downloads(bucket: str) -> None:
    """The disk talks to the server as 127.0.0.1; its links name `localhost`, as a browser on the host would."""
    settings = _settings()
    port = urlsplit(settings["endpoint"]).port
    disk = S3Disk("s3", bucket=bucket, **{**settings, "endpoint": f"http://127.0.0.1:{port}"}, public_endpoint=f"http://localhost:{port}")
    try:
        await disk.put("hello.txt", b"hello", content_type="text/plain")
        link = await disk.download_link("hello.txt")
        assert link.startswith(f"http://localhost:{port}/{bucket}/hello.txt?")
        async with httpx.AsyncClient() as http:
            got = await http.get(link)
        assert got.status_code == 200 and got.content == b"hello"
    finally:
        await disk.close()


def _keys(bucket: str) -> list[str]:
    client = _raw_client()
    try:
        return sorted(item["Key"] for item in client.list_objects_v2(Bucket=bucket).get("Contents", []))
    finally:
        client.close()


async def test_s3_a_file_replaced_through_its_link_after_the_check_is_not_copied(bucket: str) -> None:
    disk = S3Disk("s3", bucket=bucket, **_settings())
    try:
        link = await disk.upload_link("in/a.txt", content_type="text/plain", max_bytes=10)
        async with httpx.AsyncClient() as http:
            assert (await _post(http, link, b"good")).status_code in (200, 201, 204)
            checked = await disk.info("in/a.txt")
            assert await disk.read("in/a.txt", version=checked.version) == b"good"
            await disk.copy("in/a.txt", "kept/1.txt", version=checked.version)
            assert (await _post(http, link, b"evil")).status_code in (200, 201, 204)  # the link still works
        with pytest.raises(FileChanged):
            await disk.copy("in/a.txt", "kept/2.txt", version=checked.version)
        assert await disk.read("kept/1.txt") == b"good"
    finally:
        await disk.close()
    assert _keys(bucket) == ["in/a.txt", "kept/1.txt"]  # and no scratch file


@pytest.mark.parametrize("pinned", [True, False])
async def test_s3_the_server_itself_refuses_a_source_replaced_after_the_head(bucket: str, pinned: bool) -> None:
    """The swap in the moment between the disk's last HEAD and its copy: the condition on the copy catches it.
    A pinned copy fails; one without a version starts again, and takes the new file."""
    disk = S3Disk("s3", bucket=bucket, **_settings())
    real = disk._copy_object
    answers: list[str] = []

    async def swapped(source: str, key: str, etag: str, content_type: str, *, target: str) -> None:
        if key == "kept.txt" and not answers:
            await disk.put("in/a.txt", b"evil", content_type="text/html")
        try:
            await real(source, key, etag, content_type, target=target)
        except FileChanged:
            if key == "kept.txt":
                answers.append("refused")
            raise
        answers.append("copied")

    try:
        await disk.put("in/a.txt", b"good", content_type="text/plain")
        version = (await disk.info("in/a.txt")).version
        disk._copy_object = swapped  # type: ignore[method-assign]
        if pinned:
            with pytest.raises(FileChanged):
                await disk.copy("in/a.txt", "kept.txt", version=version)
        else:
            assert (await disk.copy("in/a.txt", "kept.txt")).content_type == "text/html"
            assert await disk.read("kept.txt") == b"evil"
    finally:
        await disk.close()
    assert answers == (["refused"] if pinned else ["refused", "copied"])
    assert _keys(bucket) == (["in/a.txt"] if pinned else ["in/a.txt", "kept.txt"])


async def test_s3_a_copy_drops_the_headers_the_uploader_chose(bucket: str) -> None:
    disk = S3Disk("s3", bucket=bucket, presigned_post=False, **_settings())
    try:
        link = await disk.upload_link("in/pic.png", content_type="image/png", max_bytes=100, size=6)
        extra = {"Cache-Control": "public, max-age=31536000", "Content-Encoding": "gzip", "Content-Disposition": "inline"}
        async with httpx.AsyncClient() as http:
            assert (await http.put(link.url, content=b"pixels", headers={**link.headers, **extra})).status_code == 200
        await disk.copy("in/pic.png", "kept.png")
    finally:
        await disk.close()
    client = _raw_client()
    assert client.head_object(Bucket=bucket, Key="in/pic.png")["CacheControl"] == extra["Cache-Control"]
    kept = client.head_object(Bucket=bucket, Key="kept.png")
    client.close()
    assert kept["ContentType"] == "image/png" and kept["ContentLength"] == 6
    assert not {"CacheControl", "ContentEncoding", "ContentDisposition"} & kept.keys()


async def test_s3_a_path_that_looks_like_a_copy_source_parameter_is_only_a_path(bucket: str) -> None:
    disk = S3Disk("s3", bucket=bucket, **_settings())
    try:
        await disk.put("a.txt", b"plain")
        with pytest.raises(FileNotFoundError):
            await disk.copy("a.txt?versionId=1", "b.txt")
        await disk.put("a.txt?versionId=1 \u00e9+%.txt", b"odd")
        await disk.copy("a.txt?versionId=1 \u00e9+%.txt", "b \u00e9+?.txt")
        assert await disk.read("b \u00e9+?.txt") == b"odd"
    finally:
        await disk.close()
