"""REST multipart: an action taking an Upload accepts `multipart/form-data`, capped by
REQUEST_UPLOAD_MAX_BYTES and spooled; every spool is closed when the request ends, whatever the
outcome (tests/apps/uploaddoor.py)."""

import logging
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast import Bast, Settings, _json
from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.storage.disks import Disks
from tests.support.body import drive
from tests.uploads.support import APP_KEY, reference

APP = "tests.apps.uploaddoor"
CAP = 4096
CSV = b"name,email\nAda,ada@example.com\n"


def error(code: str, message: str, details: Any = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details}}


TOO_LARGE = error("too_large", f"The request body is larger than allowed ({CAP} bytes)")
UNSUPPORTED = error("unsupported_media_type", "This action does not accept a body of this content type")


@pytest.fixture
def app(tmp_path: Path, fresh_process: None) -> Bast:
    settings = Settings(
        storage_root=str(tmp_path / "store"), app_key=SecretStr(APP_KEY), request_upload_max_bytes=CAP,
        request_max_bytes=CAP // 4,
    )
    return Bast(modules=[APP], features=["storage"], settings=settings)


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


class _Recording(SpooledTemporaryFile[bytes]):
    """A spool that records how many bytes it held each time it was written to."""

    def __init__(self, sizes: list[int]) -> None:
        super().__init__(max_size=1024 * 1024)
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
    """Every spool the multipart parser makes, to check each is closed."""
    from bast.uploads import multipart

    made: list[SpooledTemporaryFile[bytes]] = []

    def spool() -> SpooledTemporaryFile[bytes]:
        made.append(_Recording(sizes))
        return made[-1]

    monkeypatch.setattr(multipart, "_spool", spool)
    yield made


def disks() -> Disks:
    storage = get_hooks().storage
    assert storage is not None
    return storage


def stored(tmp_path: Path) -> list[str]:
    """The files on the local disk (its files live under `files/`)."""
    root = tmp_path / "store" / "files"
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()) if root.exists() else []


async def test_multipart_file_reaches_handler(client: httpx.AsyncClient, tmp_path: Path) -> None:
    response = await client.post("/api/store-file", files={"file": ("people.csv", CSV, "text/csv")})
    assert response.status_code == 200, response.text
    assert response.json() == {
        "filename": "people.csv",
        "content_type": "text/csv",
        "size": len(CSV),
        "text": CSV.decode(),
        "note": "",
        "tags": None,
    }
    assert stored(tmp_path) == ["saved/file.txt"]
    assert await disks().get().read("saved/file.txt") == CSV


async def test_multipart_with_json_part_and_fields(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/store-file",
        files={"file": ("a.txt", b"hi", "text/plain")},
        data={"_json": _json.dumps({"note": "from json"}).decode(), "tags": '["a", "b"]'},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["note"], body["tags"], body["text"]) == ("from json", ["a", "b"], "hi")
    # A form value that is not JSON is kept as a string.
    plain = await client.post("/api/store-file", files={"file": ("a.txt", b"hi", "text/plain")}, data={"note": "plain words"})
    assert plain.status_code == 200, plain.text
    assert plain.json()["note"] == "plain words"


async def test_repeated_file_parts_fill_a_list(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/store-many", files=[("files", ("a.txt", b"a", "text/plain")), ("files", ("b.txt", b"b", "text/plain"))]
    )
    assert response.status_code == 200, response.text
    assert response.json() == ["a.txt", "b.txt"]


@pytest.mark.parametrize(
    ("data", "files"),
    [
        pytest.param({"_json": '{"note": "x"}', "note": "y"}, None, id="field also in _json"),
        pytest.param({"_json": "[1]"}, None, id="_json not an object"),
        pytest.param(None, [("file", ("a.txt", b"a", "text/plain")), ("file", ("b.txt", b"b", "text/plain"))], id="file twice"),
    ],
)
async def test_duplicate_or_bad_fields_invalid(
    client: httpx.AsyncClient, spools: list[SpooledTemporaryFile[bytes]], data: Any, files: Any
) -> None:
    files = files or {"file": ("a.txt", b"a", "text/plain")}
    response = await client.post("/api/store-file", data=data, files=files)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"
    assert all(s.closed for s in spools)  # httpx sends the fields first: `_json` may be refused before any file


async def test_a_json_part_that_is_not_an_object_is_refused_naming_it(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/store-file", data={"_json": "[1]"}, files={"file": ("a.txt", b"a", "text/plain")})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["details"] == {"_json": [{"code": "not_a_json_object", "message": "Not a JSON object"}]}


async def test_content_length_over_cap_413_without_reading(app: Bast, tmp_path: Path) -> None:
    received: list[object] = []

    async def receive() -> dict[str, Any]:
        received.append(True)
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/api/store-file", "raw_path": b"/api/store-file", "root_path": "", "query_string": b"",
        "headers": [(b"host", b"test"), (b"content-type", b"multipart/form-data; boundary=x"), (b"content-length", str(CAP + 1).encode())],
        "client": ("127.0.0.1", 1), "server": ("test", 80),
    }  # fmt: skip
    await app(scope, receive, send)
    assert sent[0]["status"] == 413
    assert _json.loads(sent[1]["body"]) == TOO_LARGE
    assert received == []
    assert stored(tmp_path) == []


async def test_chunked_over_cap_413(
    client: httpx.AsyncClient, spools: list[SpooledTemporaryFile[bytes]], sizes: list[int], tmp_path: Path
) -> None:
    boundary = "b0undary"
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="big.txt"\r\n'
        "Content-Type: text/plain\r\n\r\n"
    ).encode()
    sent: list[int] = []

    async def body() -> AsyncIterator[bytes]:  # no Content-Length: sent chunked
        yield head
        for _ in range(100):
            sent.append(1)
            yield b"x" * 1024

    response = await client.post(
        "/api/store-file", content=body(), headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}
    )
    assert response.status_code == 413
    assert response.json() == TOO_LARGE
    assert len(spools) == 1 and spools[0].closed
    assert sizes and max(sizes) <= CAP  # written to, and nothing past the cap reached the spool
    assert stored(tmp_path) == []


async def test_spools_removed_after_success_denied_invalid_error(
    client: httpx.AsyncClient, spools: list[SpooledTemporaryFile[bytes]]
) -> None:
    upload = {"file": ("a.txt", b"hello", "text/plain")}
    ok = await client.post("/api/store-file", files=upload)
    assert ok.status_code == 200, ok.text
    denied = await client.post("/api/store-denied", files=upload)
    assert denied.status_code == 403, denied.text
    # Refused by the parameter's Accept rules.
    invalid = await client.post("/api/store-file", files={"file": ("a.bin", b"x", "application/octet-stream")})
    assert invalid.status_code == 422, invalid.text
    broken = await client.post("/api/store-broken", files=upload)
    assert broken.status_code == 500, broken.text
    assert len(spools) == 4
    assert all(s.closed for s in spools)


async def test_multipart_on_non_upload_route_415(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/echo", data={"text": "hi"}, files={"other": ("a.txt", b"a", "text/plain")})
    assert response.status_code == 415
    assert response.json() == UNSUPPORTED


async def test_multipart_on_non_upload_route_refuses_the_caller_first(client: httpx.AsyncClient) -> None:
    # An organization header without the `organizations` feature refuses the caller: that comes
    # before the 415, as a refused caller always comes before its input.
    response = await client.post(
        "/api/echo", files={"other": ("a.txt", b"a", "text/plain")}, headers={"X-Organization": "1"}
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"


async def test_single_upload_in_json_and_as_a_part_still_sent_more_than_once(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/store-file",
        data={"_json": _json.dumps({"file": reference()}).decode()},
        files={"file": ("a.txt", b"a", "text/plain")},
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["message"] == "'file' was sent more than once"


async def test_other_content_type_on_upload_route_415(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/store-file", content=b"file=x", headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert response.status_code == 415
    assert response.json() == UNSUPPORTED


async def test_other_content_type_on_upload_route_refused_unread(app: Bast) -> None:
    sent = await drive(app, "/api/store-file", [b"file=", b"x" * 100], headers={"content-type": "text/csv"})
    assert (sent.status, sent.json(), sent.taken) == (415, UNSUPPORTED, 0)


async def test_absurd_content_length_on_upload_route_413_unread(app: Bast) -> None:
    headers = {"content-type": "multipart/form-data; boundary=x", "content-length": "9" * 5000}
    sent = await drive(app, "/api/store-file", [b"--x\r\n"], headers=headers)
    assert (sent.status, sent.json(), sent.taken) == (413, TOO_LARGE, 0)


async def test_upload_route_takes_more_than_request_max_bytes(client: httpx.AsyncClient) -> None:
    # REQUEST_MAX_BYTES is CAP // 4 here: the upload route allows up to CAP.
    response = await client.post("/api/store-file", files={"file": ("a.txt", b"a" * (CAP // 2), "text/plain")})
    assert response.status_code == 200, response.text
    assert response.json()["size"] == CAP // 2


async def test_unknown_file_field_invalid(client: httpx.AsyncClient, spools: list[SpooledTemporaryFile[bytes]]) -> None:
    response = await client.post(
        "/api/store-file", files={"file": ("a.txt", b"a", "text/plain"), "note": ("n.txt", b"n", "text/plain")}
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"
    assert "note" in response.text
    assert all(s.closed for s in spools)


async def test_json_body_with_reference_still_works(client: httpx.AsyncClient, tmp_path: Path) -> None:
    await disks().get().put("uploads/a.csv", CSV, content_type="text/csv")
    token = reference("uploads/a.csv", organization_id=None, actor_type="anonymous", actor_id=None)
    response = await client.post("/api/store-file", json={"file": token, "note": "by reference"})
    assert response.status_code == 200, response.text
    assert (response.json()["text"], response.json()["note"]) == (CSV.decode(), "by reference")


async def test_json_body_over_cap_on_upload_route_413(client: httpx.AsyncClient) -> None:
    # JSON names files by reference only: it keeps REQUEST_MAX_BYTES (CAP // 4 here), even on an
    # upload route; only a multipart body may be as large as REQUEST_UPLOAD_MAX_BYTES.
    response = await client.post("/api/store-file", json={"file": "x", "note": "n" * (CAP // 4)})
    assert response.status_code == 413
    assert response.json() == error("too_large", f"The request body is larger than allowed ({CAP // 4} bytes)")

    async def body() -> AsyncIterator[bytes]:  # chunked: the count stops it
        yield b'{"note": "'
        for _ in range(10):
            yield b"n" * 1024
        yield b'"}'

    chunked = await client.post("/api/store-file", content=body(), headers={"Content-Type": "application/json"})
    assert chunked.status_code == 413
    # A route without an upload is capped by REQUEST_MAX_BYTES instead, a quarter of it here.
    echo = await client.post("/api/echo", json={"text": "n" * (CAP // 4)})
    assert (echo.status_code, echo.json()["error"]["message"]) == (413, f"The request body is larger than allowed ({CAP // 4} bytes)")


async def test_denied_caller_stores_nothing(client: httpx.AsyncClient, tmp_path: Path) -> None:
    response = await client.post("/api/store-denied", files={"file": ("a.txt", b"hello", "text/plain")})
    assert response.status_code == 403, response.text
    assert stored(tmp_path) == []


def test_missing_python_multipart_config_error(tmp_path: Path, fresh_process: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "python_multipart", None)  # import python_multipart -> ImportError
    settings = Settings(storage_root=str(tmp_path / "store"), app_key=SecretStr(APP_KEY))
    with pytest.raises(ConfigurationError, match=r"Bast\[storage\]"):
        Bast(modules=[APP], features=["storage"], settings=settings)


def test_no_upload_action_needs_no_python_multipart(tmp_path: Path, fresh_process: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "python_multipart", None)
    settings = Settings(storage_root=str(tmp_path / "store"), app_key=SecretStr(APP_KEY))
    Bast(modules=["tests.apps.bare"], features=["storage"], settings=settings)


def test_too_large_error_rendered() -> None:
    from bast.errors import TooLarge
    from bast.rest import error_response

    response = error_response(TooLarge())
    assert response.status_code == 413
    assert _json.loads(response.body) == error("too_large", "The request body is too large")


async def test_file_past_spool_memory_reaches_handler_whole(
    tmp_path: Path, fresh_process: None, spools: list[SpooledTemporaryFile[bytes]]
) -> None:
    from bast.uploads.multipart import SPOOL_MEMORY_BYTES

    settings = Settings(storage_root=str(tmp_path / "store"), app_key=SecretStr(APP_KEY))
    app = Bast(modules=[APP], features=["storage"], settings=settings)
    data = b"0123456789abcdef" * (SPOOL_MEMORY_BYTES // 8)  # 2 MB: spooled to disk part-way
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        response = await c.post("/api/store-file", files={"file": ("big.txt", data, "text/plain")})
    assert response.status_code == 200, response.text[:200]
    assert response.json()["size"] == len(data)
    assert await disks().get().read("saved/file.txt") == data
    assert len(spools) == 1 and spools[0].closed


async def test_bad_part_content_type_invalid(client: httpx.AsyncClient, spools: list[SpooledTemporaryFile[bytes]]) -> None:
    # StoreMany has no Accept rules: the type would reach `save()` and its disk unchecked.
    response = await client.post("/api/store-many", files={"files": ("a.txt", b"a", "text plain, evil")})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["details"] == {"files": [{"code": "invalid_content_type", "message": "Not a valid content type"}]}
    assert spools == [] or all(s.closed for s in spools)


def _scope(path: str, content_type: bytes) -> dict[str, Any]:
    return {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"",
        "headers": [(b"host", b"test"), (b"content-type", content_type)],
        "client": ("127.0.0.1", 1), "server": ("test", 80),
    }  # fmt: skip


async def test_disconnect_mid_part_closes_spools_quietly(
    app: Bast, spools: list[SpooledTemporaryFile[bytes]], caplog: pytest.LogCaptureFixture
) -> None:
    messages = iter([
        {"type": "http.request", "more_body": True, "body": (
            b'--xx\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n'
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
        await app(_scope("/api/store-file", b"multipart/form-data; boundary=xx"), receive, send)
    assert len(spools) == 1 and spools[0].closed
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert sent[0]["status"] == 400
    assert _json.loads(sent[1]["body"])["error"]["code"] == "bad_request"


async def test_disconnect_mid_json_body_quiet(
    app: Bast, spools: list[SpooledTemporaryFile[bytes]], caplog: pytest.LogCaptureFixture
) -> None:
    messages = iter([
        {"type": "http.request", "more_body": True, "body": b'{"file": "abc", "note": "par'},
        {"type": "http.disconnect"},
    ])  # fmt: skip

    async def receive() -> dict[str, Any]:
        return next(messages)

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    with caplog.at_level(logging.DEBUG):
        await app(_scope("/api/store-file", b"application/json"), receive, send)
    assert sent[0]["status"] == 400
    assert _json.loads(sent[1]["body"]) == error("bad_request", "The request body was not complete")
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert all(s.closed for s in spools)  # a JSON body makes none


async def test_empty_file_input_counts_as_not_sent(
    client: httpx.AsyncClient, spools: list[SpooledTemporaryFile[bytes]]
) -> None:
    # What a browser sends for a file input left empty: filename="" and no bytes (httpx would leave
    # the filename out, so the body is written by hand).
    body = (
        b'--xx\r\nContent-Disposition: form-data; name="file"; filename=""\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n\r\n--xx--\r\n"
    )
    response = await client.post(
        "/api/store-optional", content=body, headers={"Content-Type": "multipart/form-data; boundary=xx"}
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"sent": False, "file": None, "note": None, "count": 0}
    assert len(spools) == 1 and spools[0].closed


async def test_str_parameter_keeps_raw_string(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/store-optional", data={"note": "123", "count": "3"}, files={"file": ("a.txt", b"a", "text/plain")}
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"sent": True, "file": "a.txt", "note": "123", "count": 3}


@pytest.mark.parametrize("text_first", [True, False], ids=["text part first", "text part after"])
async def test_text_part_and_file_parts_under_one_list_name_sent_more_than_once(
    client: httpx.AsyncClient, text_first: bool
) -> None:
    # Only `_json` references combine with a list's file parts: a text part under the list's name
    # alongside its file parts is a duplicate, in either order.
    text = b'--xx\r\nContent-Disposition: form-data; name="files"\r\n\r\n["v1.a.b"]\r\n'
    file = b'--xx\r\nContent-Disposition: form-data; name="files"; filename="a.txt"\r\nContent-Type: text/plain\r\n\r\na\r\n'
    body = (text + file if text_first else file + text) + b"--xx--\r\n"
    response = await client.post("/api/store-many", content=body, headers={"Content-Type": "multipart/form-data; boundary=xx"})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["message"] == "'files' was sent more than once"


async def test_text_part_alone_fills_a_list(client: httpx.AsyncClient) -> None:
    # A text part with no file parts under that name is the list as JSON, as before.
    body = b'--xx\r\nContent-Disposition: form-data; name="files"\r\n\r\n[]\r\n--xx--\r\n'
    response = await client.post("/api/store-many", content=body, headers={"Content-Type": "multipart/form-data; boundary=xx"})
    assert response.status_code == 200, response.text
    assert response.json() == []


async def test_a_part_name_the_caller_chose_is_named_only_when_it_is_a_name(client: httpx.AsyncClient) -> None:
    """17tnw2bu3tv: a part's name is the caller's text; one that is not a name (an email, say) is never repeated."""
    name = b"owner@tenant.example"
    text = b'--xx\r\nContent-Disposition: form-data; name="' + name + b'"\r\n\r\n"a"\r\n'
    response = await client.post(
        "/api/store-many", content=text + text + b"--xx--\r\n", headers={"Content-Type": "multipart/form-data; boundary=xx"}
    )
    assert response.status_code == 422, response.text
    assert "owner@tenant.example" not in response.text
    assert response.json()["error"]["message"] == "A field was sent more than once"
    assert list(response.json()["error"]["details"]) == ["__root__"]
    file = b'--xx\r\nContent-Disposition: form-data; name="' + name + b'"; filename="a.txt"\r\nContent-Type: text/plain\r\n\r\na\r\n'
    response = await client.post(
        "/api/store-many", content=file + b"--xx--\r\n", headers={"Content-Type": "multipart/form-data; boundary=xx"}
    )
    assert response.status_code == 422, response.text
    assert "owner@tenant.example" not in response.text
    assert list(response.json()["error"]["details"]) == ["__root__"]


@pytest.mark.parametrize("value", [b'"' + b"a" * (1024 * 1024 + 10) + b'"', b"[" * 200 + b"]" * 200], ids=["large", "deep"])
async def test_a_refused_part_whose_name_is_not_a_name_is_not_named(client: httpx.AsyncClient, value: bytes) -> None:
    """17tnw2bu3tv, review round 2: a text part too large or nested too deeply is refused before its name is checked
    against the fields, so the name the caller chose is named only when it is a name."""
    text = b'--xx\r\nContent-Disposition: form-data; name="owner@tenant.example"\r\n\r\n' + value + b"\r\n"
    response = await client.post(
        "/api/store-many", content=text + b"--xx--\r\n", headers={"Content-Type": "multipart/form-data; boundary=xx"}
    )
    assert response.status_code in (413, 422), response.text
    assert "owner@tenant.example" not in response.text
