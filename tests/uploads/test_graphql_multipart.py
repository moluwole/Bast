"""GraphQL multipart: the multipart request spec and the `Upload` scalar, on only when the `storage`
feature is on and an action taking an `Upload` is served. The whole multipart request is capped by
REQUEST_UPLOAD_MAX_BYTES before Strawberry reads it, and every spooled file is closed when the
request ends, whatever the outcome (tests/apps/uploaddoor.py)."""

import logging
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast import Bast, Settings, _json
from bast.graphql import GraphQLApp
from bast.hooks import get_hooks
from bast.storage.disks import Disks
from tests.uploads.support import APP_KEY, reference

APP = "tests.apps.uploaddoor"
CAP = 4096
CSV = b"name,email\nAda,ada@example.com\n"
STORE_FILE = "mutation($file: Upload!) { storeFile(file: $file, note: \"n\") }"
TOO_LARGE = {
    "error": {
        "code": "too_large",
        "message": f"The request body is larger than allowed ({CAP} bytes)",
        "details": None,
    }
}
UNSUPPORTED = {"error": {"code": "bad_request", "message": "Unsupported content type", "details": None}}


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    return Settings(
        storage_root=str(tmp_path / "store"), app_key=SecretStr(APP_KEY), **{"request_upload_max_bytes": CAP, "request_max_bytes": CAP // 4, **overrides}
    )


@pytest.fixture
def app(tmp_path: Path, fresh_process: None) -> Bast:
    return Bast(modules=[APP], features=["storage"], settings=_settings(tmp_path))


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


class _Recording(SpooledTemporaryFile[bytes]):
    """A spool that records how many bytes it held each time it was written to."""

    def __init__(self, sizes: list[int], max_size: int) -> None:
        super().__init__(max_size=max_size)
        self._sizes = sizes

    def write(self, s: Any) -> int:
        written = super().write(s)
        self._sizes.append(self.tell())
        return written


@pytest.fixture
def sizes() -> list[int]:
    """The sizes the recorded spools reached, write by write."""
    return []


@pytest.fixture
def spools(monkeypatch: pytest.MonkeyPatch, sizes: list[int]) -> Iterator[list[SpooledTemporaryFile[bytes]]]:
    """Every spool the multipart form parser makes, to check each is closed."""
    from starlette import formparsers

    made: list[SpooledTemporaryFile[bytes]] = []

    def spool(max_size: int = 0) -> SpooledTemporaryFile[bytes]:
        made.append(_Recording(sizes, max_size))
        return made[-1]

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", spool)
    yield made


def disks() -> Disks:
    storage = get_hooks().storage
    assert storage is not None
    return storage


def stored(tmp_path: Path) -> list[str]:
    root = tmp_path / "store" / "files"
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()) if root.exists() else []


def form(query: str, variables: dict[str, Any], paths: dict[str, list[str]]) -> dict[str, str]:
    """The `operations` and `map` fields of a multipart request."""
    return {
        "operations": _json.dumps({"query": query, "variables": variables}).decode(),
        "map": _json.dumps(paths).decode(),
    }


def codes(body: dict[str, Any]) -> list[str]:
    return [error["extensions"]["code"] for error in body.get("errors", [])]


def _scope(content_type: bytes, length: int | None = None) -> dict[str, Any]:
    headers = [(b"host", b"test"), (b"content-type", content_type)]
    if length is not None:
        headers.append((b"content-length", str(length).encode()))
    return {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/graphql", "raw_path": b"/graphql", "root_path": "", "query_string": b"",
        "headers": headers, "client": ("127.0.0.1", 1), "server": ("test", 80),
    }  # fmt: skip


async def test_graphql_multipart_spec_upload(client: httpx.AsyncClient, tmp_path: Path) -> None:
    response = await client.post(
        "/graphql",
        data=form(STORE_FILE, {"file": None}, {"0": ["variables.file"]}),
        files={"0": ("people.csv", CSV, "text/csv")},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "data": {
            "storeFile": {
                "filename": "people.csv",
                "content_type": "text/csv",
                "size": len(CSV),
                "text": CSV.decode(),
                "note": "n",
                "tags": None,
            }
        }
    }
    assert await disks().get().read("saved/file.txt") == CSV


async def test_upload_arguments_are_the_upload_scalar(app: Bast) -> None:
    schema = str(app.graphql_schema)
    assert "scalar Upload" in schema
    assert "storeFile(file: Upload!" in schema
    assert "storeOptional(file: Upload," in schema
    assert "storeMany(files: [Upload!]!)" in schema


async def test_graphql_reference_variable(client: httpx.AsyncClient) -> None:
    await disks().get().put("uploads/a.csv", CSV, content_type="text/csv")
    token = reference("uploads/a.csv", organization_id=None, actor_type="anonymous", actor_id=None)
    response = await client.post("/graphql", json={"query": STORE_FILE, "variables": {"file": token}})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["storeFile"]["text"] == CSV.decode()
    # A reference written in the query itself.
    inline = await client.post("/graphql", json={"query": f'mutation {{ storeFile(file: "{token}") }}'})
    assert inline.json()["data"]["storeFile"]["text"] == CSV.decode(), inline.text


async def test_graphql_list_of_files(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/graphql",
        data=form(
            "mutation($files: [Upload!]!) { storeMany(files: $files) }",
            {"files": [None, None]},
            {"0": ["variables.files.0"], "1": ["variables.files.1"]},
        ),
        files={"0": ("a.txt", b"a", "text/plain"), "1": ("b.txt", b"b", "text/plain")},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"data": {"storeMany": ["a.txt", "b.txt"]}}


async def test_graphql_multipart_over_cap_413(app: Bast, client: httpx.AsyncClient, tmp_path: Path) -> None:
    # On the Content-Length: refused before a byte is read.
    received: list[object] = []

    async def receive() -> dict[str, Any]:
        received.append(True)
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(_scope(b"multipart/form-data; boundary=x", CAP + 1), receive, send)
    assert sent[0]["status"] == 413
    assert _json.loads(sent[1]["body"]) == TOO_LARGE
    assert received == []
    assert stored(tmp_path) == []


async def test_graphql_chunked_multipart_over_cap_413(
    client: httpx.AsyncClient, spools: list[SpooledTemporaryFile[bytes]], sizes: list[int], tmp_path: Path
) -> None:
    boundary = "b0undary"
    fields = form(STORE_FILE, {"file": None}, {"0": ["variables.file"]})
    head = b"".join(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    ) + (
        f'--{boundary}\r\nContent-Disposition: form-data; name="0"; filename="big.txt"\r\n'
        "Content-Type: text/plain\r\n\r\n"
    ).encode()

    async def body() -> AsyncIterator[bytes]:  # no Content-Length: sent chunked, the count stops it
        yield head
        for _ in range(100):
            yield b"x" * 1024

    response = await client.post(
        "/graphql", content=body(), headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}
    )
    assert response.status_code == 413
    assert response.json() == TOO_LARGE
    assert len(spools) == 1 and spools[0].closed
    assert sizes and max(sizes) <= CAP  # written to, and nothing past the cap reached the spool
    assert stored(tmp_path) == []


async def test_graphql_json_capped_by_request_max_bytes(client: httpx.AsyncClient) -> None:
    # A JSON operation is capped at REQUEST_MAX_BYTES (a quarter of the multipart cap here), not the upload cap.
    query = "mutation($t: String!) { echo(text: $t) }"
    under = await client.post("/graphql", json={"query": query, "variables": {"t": "n" * (CAP // 8)}})
    over = await client.post("/graphql", json={"query": query, "variables": {"t": "n" * (CAP // 4)}})
    assert under.json() == {"data": {"echo": "n" * (CAP // 8)}}
    assert (over.status_code, over.json()["error"]["message"]) == (413, f"The request body is larger than allowed ({CAP // 4} bytes)")


async def _multipart_to(app: Bast) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        return await c.post(
            "/graphql",
            data=form("mutation($t: String!) { echo(text: $t) }", {"t": "hi"}, {}),
            files={"0": ("a.txt", b"a", "text/plain")},
        )


def _graphql_app(app: Bast) -> GraphQLApp:
    from starlette.routing import Route

    route = next(r for r in app.routes if isinstance(r, Route) and r.path == "/graphql")
    assert isinstance(route.app, GraphQLApp)
    return route.app


async def test_graphql_multipart_off_without_upload_actions(tmp_path: Path, fresh_process: None) -> None:
    # The storage feature, but no action taking an Upload: multipart stays off, as before.
    bare = Bast(modules=["tests.apps.bare"], features=["storage"], settings=_settings(tmp_path))
    assert _graphql_app(bare).multipart_uploads_enabled is False
    response = await _multipart_to(bare)
    assert response.status_code == 400
    assert response.json() == UNSUPPORTED


async def test_graphql_multipart_off_without_storage(tmp_path: Path, fresh_process: None) -> None:
    # Actions taking an Upload, but no storage feature: multipart stays off, as before.
    app = Bast(modules=[APP], features=[], settings=_settings(tmp_path))
    assert _graphql_app(app).multipart_uploads_enabled is False
    response = await _multipart_to(app)
    assert response.status_code == 400
    assert response.json() == UNSUPPORTED


async def test_graphql_multipart_on_with_storage_and_upload_action(app: Bast) -> None:
    assert _graphql_app(app).multipart_uploads_enabled is True


async def test_graphql_spools_closed(client: httpx.AsyncClient, spools: list[SpooledTemporaryFile[bytes]]) -> None:
    def upload(mutation: str, content_type: str = "text/plain") -> dict[str, Any]:
        return {
            "data": form(f"mutation($file: Upload!) {{ {mutation}(file: $file) }}", {"file": None}, {"0": ["variables.file"]}),
            "files": {"0": ("a.txt", b"hello", content_type), "unmapped": ("b.txt", b"b", "text/plain")},
        }

    ok = await client.post("/graphql", **upload("storeFile"))
    assert ok.json()["data"]["storeFile"]["text"] == "hello", ok.text
    denied = await client.post("/graphql", **upload("storeDenied"))
    assert codes(denied.json()) == ["forbidden"], denied.text
    invalid = await client.post("/graphql", **upload("storeFile", "application/octet-stream"))  # refused by Accept
    assert codes(invalid.json()) == ["validation_error"], invalid.text
    broken = await client.post("/graphql", **upload("storeBroken"))
    assert codes(broken.json()) == ["internal_error"], broken.text
    assert len(spools) == 8  # the mapped file and the unmapped one, four times
    assert all(s.closed for s in spools)


async def test_graphql_accept_matches_media_type(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/graphql",
        data=form(STORE_FILE, {"file": None}, {"0": ["variables.file"]}),
        files={"0": ("a.csv", CSV, "text/csv; charset=utf-8")},
    )
    assert response.json()["data"]["storeFile"]["content_type"] == "text/csv; charset=utf-8", response.text


async def test_graphql_bad_part_content_type_invalid(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/graphql",
        data=form("mutation($files: [Upload!]!) { storeMany(files: $files) }", {"files": [None]}, {"0": ["variables.files.0"]}),
        files={"0": ("a.txt", b"a", "text plain, evil")},
    )
    body = response.json()
    assert codes(body) == ["validation_error"], response.text
    assert body["errors"][0]["extensions"]["details"] == {"files": [{"code": "invalid_content_type", "message": "Not a valid content type"}]}


async def test_graphql_empty_file_input_counts_as_not_sent(
    client: httpx.AsyncClient, spools: list[SpooledTemporaryFile[bytes]]
) -> None:
    fields = form("mutation($file: Upload) { storeOptional(file: $file) }", {"file": None}, {"0": ["variables.file"]})
    body = b"".join(
        f'--xx\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    ) + b'--xx\r\nContent-Disposition: form-data; name="0"; filename=""\r\nContent-Type: application/octet-stream\r\n\r\n\r\n--xx--\r\n'
    response = await client.post("/graphql", content=body, headers={"Content-Type": "multipart/form-data; boundary=xx"})
    assert response.status_code == 200, response.text
    assert response.json() == {"data": {"storeOptional": {"sent": False, "file": None, "note": None, "count": 0}}}
    assert len(spools) == 1 and spools[0].closed


async def test_graphql_file_outside_an_upload_argument_refused(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/graphql",
        data=form(
            "mutation($file: Upload!, $data: JSON) { storeWithData(file: $file, data: $data) }",
            {"file": None, "data": {"x": None}},
            {"0": ["variables.file"], "1": ["variables.data.x"]},
        ),
        files={"0": ("a.txt", b"a", "text/plain"), "1": ("b.txt", b"b", "text/plain")},
    )
    body = response.json()
    assert codes(body) == ["validation_error"], response.text
    assert body["errors"][0]["extensions"]["details"] == {"data": [{"code": "not_an_upload_field", "message": "Not an upload field"}]}


async def test_graphql_file_in_a_typed_argument_is_a_bad_request(client: httpx.AsyncClient) -> None:
    # A typed argument's scalar refuses the file itself: a bad variable, so `bad_request` (only an
    # untyped JSON argument reaches the upload check, as above, and gets `validation_error`).
    response = await client.post(
        "/graphql",
        data=form("mutation($t: String!) { echo(text: $t) }", {"t": None}, {"0": ["variables.t"]}),
        files={"0": ("a.txt", b"a", "text/plain")},
    )
    assert codes(response.json()) == ["bad_request"], response.text


async def test_graphql_bad_map_bad_request(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/graphql",
        data=form("mutation($files: [Upload!]!) { storeMany(files: $files) }", {"files": []}, {"0": ["variables.files.5"]}),
        files={"0": ("a.txt", b"a", "text/plain")},
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "bad_request"


async def test_graphql_malformed_multipart_bad_request(client: httpx.AsyncClient) -> None:
    response = await client.post("/graphql", content=b"garbage", headers={"Content-Type": "multipart/form-data"})
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "bad_request"


async def test_graphql_disconnect_mid_part_closes_spools_quietly(
    app: Bast, spools: list[SpooledTemporaryFile[bytes]], caplog: pytest.LogCaptureFixture
) -> None:
    fields = form(STORE_FILE, {"file": None}, {"0": ["variables.file"]})
    head = b"".join(
        f'--xx\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    )
    messages = iter([
        {"type": "http.request", "more_body": True, "body": head + (
            b'--xx\r\nContent-Disposition: form-data; name="0"; filename="a.txt"\r\n'
            b"Content-Type: text/plain\r\n\r\npartial data"
        )},
        {"type": "http.disconnect"},
    ])  # fmt: skip

    async def receive() -> dict[str, Any]:
        return next(messages)

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    with caplog.at_level(logging.DEBUG):
        await app(_scope(b"multipart/form-data; boundary=xx"), receive, send)
    assert len(spools) == 1 and spools[0].closed
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert sent[0]["status"] == 400
    assert _json.loads(sent[1]["body"])["error"]["code"] == "bad_request"


def test_model_named_upload_clashes_with_the_scalar() -> None:
    from bast import Action, Context
    from bast import graphql as graphql_door
    from bast.actions import spec_for
    from bast.errors import ConfigurationError
    from bast.models import Model, registry
    from bast.storage import Upload as UploadParam

    class Upload(Model):
        size: int

    try:

        class KeepUpload(Action):
            """Keep an upload."""

            policy = "public"

            async def handle(self, ctx: Context, file: UploadParam) -> Upload:
                return Upload(size=file.size)

        with pytest.raises(ConfigurationError, match="Upload scalar"):
            graphql_door.build_schema([spec_for(KeepUpload)])
    finally:
        registry.unregister("Upload")


async def test_graphql_upload_takes_only_a_string_or_a_file(client: httpx.AsyncClient) -> None:
    for value in (5, {"disk": "local", "path": "org-1/a.csv", "organization_id": 1}):
        response = await client.post("/graphql", json={"query": STORE_FILE, "variables": {"file": value}})
        body = response.json()
        assert body["data"] is None and codes(body) == ["bad_request"], response.text


async def test_graphql_file_mapped_to_two_paths_bad_request(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/graphql",
        data=form(
            "mutation($a: Upload!, $b: Upload!) { storeFile(file: $a) other: storeFile(file: $b) }",
            {"a": None, "b": None},
            {"0": ["variables.a", "variables.b"]},
        ),
        files={"0": ("a.txt", b"a", "text/plain")},
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "bad_request"


async def test_graphql_file_mapped_outside_variables_bad_request(client: httpx.AsyncClient) -> None:
    for path in ("operationName", "query"):
        response = await client.post(
            "/graphql",
            data=form(STORE_FILE, {"file": None}, {"0": [path]}),
            files={"0": ("secret-name.txt", b"a", "text/plain")},
        )
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "bad_request"
        assert "secret-name" not in response.text


@pytest.mark.parametrize("paths", ['["variables.file"]', '"variables.file"', "5", "null"])
async def test_graphql_map_not_an_object_bad_request(client: httpx.AsyncClient, paths: str) -> None:
    fields = {"operations": _json.dumps({"query": STORE_FILE, "variables": {"file": None}}).decode(), "map": paths}
    response = await client.post("/graphql", data=fields, files={"0": ("a.txt", b"a", "text/plain")})
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "bad_request"


async def test_graphql_map_path_of_bare_variables_bad_request(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/graphql",
        data=form(STORE_FILE, {"file": None}, {"0": ["variables"]}),
        files={"0": ("a.txt", b"a", "text/plain")},
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "bad_request"


async def test_graphql_map_sent_as_a_file_part_bad_request(client: httpx.AsyncClient) -> None:
    operations = _json.dumps({"query": STORE_FILE, "variables": {"file": None}}).decode()
    response = await client.post(
        "/graphql",
        data={"operations": operations},
        files={"map": ("map.json", b'{"0": ["variables.file"]}', "application/json"), "0": ("a.txt", b"a", "text/plain")},
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "bad_request"


async def test_graphql_one_file_read_by_concurrent_fields_gives_each_the_right_bytes(
    tmp_path: Path, fresh_process: None
) -> None:
    # One variable used by three Query fields: each gets its own Upload over the one spool (3 MB, so
    # on disk), and the fields run at once. Each must read the bytes sent, not a mix of the others'.
    import hashlib
    import os

    app = Bast(modules=[APP], features=["storage"], settings=_settings(tmp_path, request_upload_max_bytes=4 * 1024 * 1024))
    content = os.urandom(3 * 1024 * 1024)
    expected = hashlib.sha256(content).hexdigest()
    query = "query($f: Upload!) { a: digestUpload(file: $f) b: digestUpload(file: $f) c: digestUpload(file: $f) }"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for _ in range(3):
            response = await client.post(
                "/graphql",
                data=form(query, {"f": None}, {"0": ["variables.f"]}),
                files={"0": ("data.bin", content, "application/octet-stream")},
            )
            assert response.status_code == 200, response.text
            assert response.json() == {"data": {"a": expected, "b": expected, "c": expected}}


@pytest.mark.parametrize("field", ["operations", "map"])
async def test_operations_or_map_nested_past_the_json_depth_cap_is_400(
    client: httpx.AsyncClient, field: str, caplog: pytest.LogCaptureFixture
) -> None:
    """`REQUEST_MAX_JSON_DEPTH` (64): the form's JSON is measured before it is decoded, as a JSON body is."""
    fields = form(STORE_FILE, {"file": None}, {"0": ["variables.file"]})
    deep = "[" * 1000 + "]" * 1000
    fields[field] = fields[field][:-1] + ', "deep": ' + deep + "}"
    with caplog.at_level(logging.ERROR):
        response = await client.post("/graphql", data=fields, files={"0": ("people.csv", CSV, "text/csv")})
    assert response.status_code == 400, response.text
    if field == "operations":
        assert response.json() == {
            "error": {"code": "bad_request", "message": "The JSON is nested more deeply than allowed (64 levels)", "details": None}
        }
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
