"""Part headers on both multipart doors: an over-long `Content-Disposition` is refused by the parser,
`filename*` never stands in for `filename`, and a filename has a length limit of its own, so an audit
entry never depends on the parser's limits (tests/apps/uploaddoor.py)."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from bast import Bast, Settings, _json
from tests.uploads.support import APP_KEY

APP = "tests.apps.uploaddoor"
BOUNDARY = "xx"
CONTENT_TYPE = {"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"}
STORE_OPTIONAL = "mutation($file: Upload) { storeOptional(file: $file) }"


@pytest.fixture
async def client(tmp_path: Path, fresh_process: None) -> AsyncIterator[httpx.AsyncClient]:
    settings = Settings(storage_root=str(tmp_path / "store"), app_key=SecretStr(APP_KEY), request_upload_max_bytes=64 * 1024, request_max_bytes=64 * 1024)
    app = Bast(modules=[APP], features=["storage"], settings=settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


def _part(disposition: str, content: bytes = b"a,b\n", content_type: str | None = "text/csv") -> bytes:
    head = f"--{BOUNDARY}\r\nContent-Disposition: {disposition}\r\n"
    if content_type is not None:
        head += f"Content-Type: {content_type}\r\n"
    return head.encode() + b"\r\n" + content + b"\r\n"


def _body(*parts: bytes) -> bytes:
    return b"".join(parts) + f"--{BOUNDARY}--\r\n".encode()


def _graphql_body(file_part: bytes) -> bytes:
    operations = _json.dumps({"query": STORE_OPTIONAL, "variables": {"file": None}}).decode()
    fields = {"operations": operations, "map": _json.dumps({"0": ["variables.file"]}).decode()}
    text = [_part(f'form-data; name="{name}"', value.encode(), None) for name, value in fields.items()]
    return _body(*text, file_part)


async def _rest(client: httpx.AsyncClient, *parts: bytes) -> httpx.Response:
    return await client.post("/api/store-optional", content=_body(*parts), headers=CONTENT_TYPE)


async def _graphql(client: httpx.AsyncClient, file_part: bytes) -> httpx.Response:
    return await client.post("/graphql", content=_graphql_body(file_part), headers=CONTENT_TYPE)


async def test_over_long_part_header_refused_on_both_doors(client: httpx.AsyncClient) -> None:
    huge = _part(f'form-data; name="file"; filename="{"a" * 9000}.csv"')
    rest = await _rest(client, huge)
    assert (rest.status_code, rest.json()["error"]["code"]) == (422, "validation_error"), rest.text
    graphql = await _graphql(client, huge.replace(b'name="file"', b'name="0"'))
    assert (graphql.status_code, graphql.json()["error"]["code"]) == (400, "bad_request"), graphql.text


async def test_filename_star_does_not_override_filename_on_both_doors(client: httpx.AsyncClient) -> None:
    disposition = "form-data; name=\"{}\"; filename=\"plain.csv\"; filename*=UTF-8''%0D%0Aother.csv"
    rest = await _rest(client, _part(disposition.format("file")))
    assert rest.status_code == 200, rest.text
    assert rest.json()["file"] == "plain.csv"
    graphql = await _graphql(client, _part(disposition.format("0")))
    assert graphql.status_code == 200, graphql.text
    assert graphql.json()["data"]["storeOptional"]["file"] == "plain.csv"


async def test_file_named_only_by_filename_star_refused_on_both_doors(client: httpx.AsyncClient) -> None:
    # RFC 7578 says senders should not use `filename*`; the parser ignores it. Such a part is not
    # taken as a text field (its bytes would be read as a reference): it is refused, saying why.
    disposition = "form-data; name=\"{}\"; filename*=UTF-8''%C3%A9.csv"
    rest = await _rest(client, _part(disposition.format("file")))
    assert rest.status_code == 422, rest.text
    assert rest.json()["error"]["message"] == "'file' names its file only with filename*: send filename"
    assert rest.json()["error"]["details"] == {"file": [{"code": "filename_required", "message": "Send filename, not only filename*"}]}
    graphql = await _graphql(client, _part(disposition.format("0")))
    assert graphql.status_code == 400, graphql.text
    assert graphql.json()["error"]["message"] == "The multipart request's map names a part that is not a file"


async def test_long_filename_refused_on_both_doors(client: httpx.AsyncClient) -> None:
    long_name = "é" * 513 + ".csv"  # 1030 bytes of UTF-8: past the 1024-byte limit
    disposition = 'form-data; name="{}"; filename="' + long_name + '"'
    rest = await _rest(client, _part(disposition.format("file")))
    assert rest.status_code == 422, rest.text
    assert rest.json()["error"]["details"] == {"file": [{"code": "filename_too_long", "message": "Filename too long"}]}
    graphql = await _graphql(client, _part(disposition.format("0")))
    assert graphql.status_code == 200, graphql.text
    assert graphql.json()["errors"][0]["extensions"]["details"] == {"file": [{"code": "filename_too_long", "message": "Filename too long"}]}


async def test_filename_at_the_limit_kept_on_both_doors(client: httpx.AsyncClient) -> None:
    name = "a" * 1020 + ".csv"  # 1024 bytes
    disposition = 'form-data; name="{}"; filename="' + name + '"'
    rest = await _rest(client, _part(disposition.format("file")))
    assert (rest.status_code, rest.json()["file"]) == (200, name), rest.text
    graphql = await _graphql(client, _part(disposition.format("0")))
    assert graphql.json()["data"]["storeOptional"]["file"] == name, graphql.text
