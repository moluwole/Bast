"""The direct-upload flow on an S3 disk (MinIO): an upload link with a reference, the client's
presigned POST, then the action reads the file by reference through every door. Skipped unless
`TEST_S3_URL` is set (see tests/storage/test_s3_minio.py):

    TEST_S3_URL=http://ACCESS_KEY:SECRET_KEY@localhost:9000

It pins what resolution relies on: S3 keeps the content type the link signed, so the exact
comparison in `bast.uploads.resolve` holds (tests/apps/testing_upload_app.py)."""

import os
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from pydantic import SecretStr

from bast import Settings
from bast._context import Actor, context
from bast.storage import disk
from bast.testing import TestClient, Via
from tests.testing.conftest import built_app

URL = os.environ.get("TEST_S3_URL")
APP_MODULE = "tests.apps.testing_upload_app"
CSV = b"name,email\nAda,ada@example.com\n"
EVERY_DOOR: tuple[Via, ...] = ("rest", "graphql", "tool", "internal")

pytestmark = [pytest.mark.s3, pytest.mark.skipif(not URL, reason="TEST_S3_URL is not set")]


def _parts() -> tuple[str, str, str]:
    assert URL
    parts = urlsplit(URL)
    assert parts.username and parts.password
    return f"{parts.scheme}://{parts.hostname}:{parts.port}", parts.username, parts.password


@pytest.fixture
def bucket() -> Iterator[str]:
    """A new empty bucket, emptied and deleted afterwards."""
    from botocore.session import get_session

    endpoint, key, secret = _parts()
    client: Any = get_session().create_client(
        "s3", region_name="us-east-1", endpoint_url=endpoint, aws_access_key_id=key, aws_secret_access_key=secret
    )
    name = f"bast-test-{uuid.uuid4().hex[:16]}"
    client.create_bucket(Bucket=name)
    yield name
    for item in client.list_objects_v2(Bucket=name).get("Contents", []):
        client.delete_object(Bucket=name, Key=item["Key"])
    client.delete_bucket(Bucket=name)
    client.close()


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None, bucket: str) -> AsyncIterator[TestClient]:
    endpoint, key, secret = _parts()
    update: dict[str, Any] = {
        "storage_root": str(tmp_path / "store"),
        "storage_disk": "spaces",
        "spaces_key": key,
        "spaces_secret": SecretStr(secret),
        "spaces_region": "us-east-1",
        "spaces_bucket": bucket,
        "spaces_endpoint": endpoint,
        "spaces_path_style": True,
    }
    features = ("database", "auth", "organizations", "storage", "mcp")
    async with built_app(APP_MODULE, features, tmp_path, settings.model_copy(update=update)) as built, TestClient(built) as c:
        yield c


async def test_reference_flow_on_s3(client: TestClient) -> None:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(org=acme, role="admin")
    assert acme.id is not None and ada.id is not None
    view = client.as_user(ada, acme)
    async with context(actor=Actor(type="user", id=str(ada.id)), org=acme.id):
        link = await disk().upload_link("in/people.csv", content_type="text/csv", max_bytes=100, expires_in=timedelta(minutes=5))
    assert link.method == "POST" and link.reference is not None

    # Before the file arrives: the one message that says to try again.
    early = await view.call("read_upload", {"file": link.reference}, via="rest")
    assert (early.error, early.message) == ("validation_error", "The upload has not arrived")

    async with httpx.AsyncClient() as http:
        # S3 itself holds the client to the link: another content type, or more bytes, is refused.
        wrong_type = await http.post(link.url, data={**link.fields, "Content-Type": "image/png"}, files={"file": ("x", CSV, "image/png")})
        assert wrong_type.status_code == 403, wrong_type.text
        too_big = await http.post(link.url, data=link.fields, files={"file": ("x", b"x" * 200, "text/csv")})
        assert too_big.status_code == 400, too_big.text
        sent = await http.post(link.url, data=link.fields, files={"file": ("people.csv", CSV, "text/csv")})
        assert sent.status_code in (200, 201, 204), sent.text

    expected = {
        "filename": None,
        "content_type": "text/csv",
        "size": len(CSV),
        "text": CSV.decode(),
        "note": "",
        "organization_id": acme.id,
    }
    for via in EVERY_DOOR:
        assert (await view.call("read_upload", {"file": link.reference}, via=via)).ok() == expected, via

    # Another member of the same organization cannot use it.
    bob = await client.users.create(org=acme, role="admin")
    other = await client.as_user(bob, acme).call("read_upload", {"file": link.reference}, via="rest")
    assert (other.error, other.message) == ("validation_error", "The upload reference is not valid")
