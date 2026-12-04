"""Signed local links: `LocalDisk.download_link` / `upload_link`, and the routes that serve them."""

import os
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from bast.app import Bast
from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import mail as mail_module
from bast.storage.links import sign_link, storage_key, verify_link
from bast.storage.local import LocalDisk
from bast.storage.routes import storage_routes

KEY = b"k" * 32
BASE = "http://testserver"
NOW = 1_800_000_000.0


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def disk(tmp_path: Path, clock: Clock) -> LocalDisk:
    return LocalDisk("local", tmp_path / "root", url=BASE, signing_key=KEY, clock=clock)


@pytest.fixture
async def client(disk: LocalDisk, tmp_path: Path, clock: Clock) -> AsyncIterator[httpx.AsyncClient]:
    other = LocalDisk("other", tmp_path / "other", url=BASE, signing_key=KEY, clock=clock)
    app = Starlette(routes=storage_routes({"local": disk, "other": other}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as c:
        yield c


def _with_query(url: str, **changes: str | None) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    for name, value in changes.items():
        if value is None:
            query.pop(name, None)
        else:
            query[name] = value
    return urlunsplit(parts._replace(query=urlencode(query)))


def _with_path(url: str, path: str) -> str:
    return urlunsplit(urlsplit(url)._replace(path=path))


async def _raw_request(
    app: Starlette, method: str, path: str, query: str, headers: list[tuple[bytes, bytes]], body: list[bytes]
) -> list[dict[str, Any]]:
    """Call `app` with a hand-built ASGI scope (`path` as the server decoded it); the messages it sent."""
    messages = [{"type": "http.request", "body": chunk, "more_body": i < len(body) - 1} for i, chunk in enumerate(body)]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": query.encode(),
        "headers": headers, "scheme": "http", "server": ("testserver", 80), "client": ("1.2.3.4", 1),
        "root_path": "", "http_version": "1.1", "asgi": {"version": "3.0"},
    }  # fmt: skip
    await app(scope, receive, send)  # pyright: ignore[reportArgumentType]
    return sent


# -- signing ------------------------------------------------------------------------------------


def test_sign_and_verify_round_trip() -> None:
    fields: dict[str, Any] = {"method": "GET", "disk": "local", "path": "a/b.txt", "expires": 100, "extra": {}}
    signature = sign_link(KEY, **fields)
    assert "=" not in signature and "+" not in signature and "/" not in signature  # base64url, unpadded
    assert verify_link(KEY, signature, **fields)
    assert not verify_link(b"x" * 32, signature, **fields)
    for change in (
        {"method": "PUT"},
        {"disk": "other"},
        {"path": "a/c.txt"},
        {"expires": 101},
        {"extra": {"filename": "x"}},
    ):
        assert not verify_link(KEY, signature, **{**fields, **change})
    assert not verify_link(KEY, signature + "A", **fields)
    assert not verify_link(KEY, "é" + signature[1:], **fields)  # non-ASCII never raises
    assert not verify_link(KEY, "", **fields)


def test_signature_fields_cannot_be_shifted_between_each_other() -> None:
    a = sign_link(KEY, method="GET", disk="a/b", path="c", expires=1, extra={})
    b = sign_link(KEY, method="GET", disk="a", path="b/c", expires=1, extra={})
    assert a != b


def test_storage_key_derives_from_app_key(settings: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import SecretStr

    from bast import settings as bast_settings

    key = storage_key()
    assert key is not None and len(key) == 32
    assert key != settings.app_key.get_secret_value().encode()
    monkeypatch.setattr(bast_settings, "_settings", settings.model_copy(update={"app_key": SecretStr("short")}))
    assert storage_key() is None
    monkeypatch.setattr(bast_settings, "_settings", settings.model_copy(update={"app_key": None}))
    assert storage_key() is None


async def test_links_without_a_key_are_a_configuration_error(tmp_path: Path) -> None:
    disk = LocalDisk("local", tmp_path, url=BASE, signing_key=None)
    with pytest.raises(ConfigurationError, match="APP_KEY"):
        await disk.download_link("a.txt")
    with pytest.raises(ConfigurationError, match="APP_KEY"):
        await disk.upload_link("a.txt", content_type="text/plain", max_bytes=10)


def test_a_short_key_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        LocalDisk("local", tmp_path, url=BASE, signing_key=b"short")


async def test_download_link_shape(disk: LocalDisk) -> None:
    url = await disk.download_link("reports/q 1 #?%.csv", expires_in=timedelta(minutes=5))
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}" == BASE
    assert parts.path == "/storage/local/" + quote("reports/q 1 #?%.csv", safe="/")
    query = dict(parse_qsl(parts.query))
    assert query["expires"] == str(int(NOW) + 300)
    assert set(query) == {"expires", "signature"}


async def test_upload_link_shape(disk: LocalDisk) -> None:
    link = await disk.upload_link("in/a.png", expires_in=timedelta(minutes=5), content_type="image/png", max_bytes=99)
    assert link.method == "PUT"
    assert link.headers == {"Content-Type": "image/png"}
    assert link.expires_at.timestamp() == int(NOW) + 300
    assert link.url.startswith(f"{BASE}/storage/local/in/a.png?")
    query = dict(parse_qsl(urlsplit(link.url).query))
    assert query["max_bytes"] == "99" and query["content_type"] == "image/png"


async def test_url_trailing_slash_is_not_doubled(tmp_path: Path) -> None:
    disk = LocalDisk("local", tmp_path, url=BASE + "/", signing_key=KEY)
    assert (await disk.download_link("a.txt")).startswith(f"{BASE}/storage/local/a.txt?")


# -- download -----------------------------------------------------------------------------------


async def test_local_download_link_works(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    await disk.put("docs/a.pdf", b"%PDF-1.4 hello", content_type="application/pdf")
    response = await client.get(await disk.download_link("docs/a.pdf"))
    assert response.status_code == 200
    assert response.content == b"%PDF-1.4 hello"
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-length"] == "14"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "content-disposition" not in response.headers  # a safe type, no filename: inline


async def test_download_of_unusual_path(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    path = "ünï/50% off #1?.txt"
    await disk.put(path, b"x", content_type="text/plain")
    response = await client.get(await disk.download_link(path))
    assert response.status_code == 200 and response.content == b"x"


async def test_download_streams_large_file(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    data = bytes(range(256)) * 4096 * 3  # 3 MB
    await disk.put("big.bin", data)
    response = await client.get(await disk.download_link("big.bin"))
    assert response.status_code == 200 and response.content == data
    assert response.headers["content-type"] == "application/octet-stream"


@pytest.mark.parametrize(
    "content_type",
    ["text/html", "TEXT/HTML; charset=utf-8", "image/svg+xml", "application/xml", "text/xml",
     "application/javascript", "text/javascript", "application/xhtml+xml", "application/octet-stream",
     "application/x-whatever", None],
)  # fmt: skip
async def test_unsafe_types_are_downloaded_as_attachments(
    disk: LocalDisk, client: httpx.AsyncClient, content_type: str | None
) -> None:
    await disk.put("up/evil.html", b"<script>alert(1)</script>", content_type=content_type)
    response = await client.get(await disk.download_link("up/evil.html"))
    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-disposition"] == "attachment; filename=\"evil.html\"; filename*=UTF-8''evil.html"


@pytest.mark.parametrize(
    "content_type",
    ["image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "application/pdf",
     "text/plain; charset=utf-8", "audio/mpeg", "video/mp4", "IMAGE/PNG"],
)  # fmt: skip
async def test_safe_types_are_served_inline(disk: LocalDisk, client: httpx.AsyncClient, content_type: str) -> None:
    await disk.put("f", b"x", content_type=content_type)
    response = await client.get(await disk.download_link("f"))
    assert response.status_code == 200
    assert response.headers["content-type"] == content_type.lower()  # normalised: lowercased essence
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "content-disposition" not in response.headers


async def test_download_with_filename_is_an_attachment(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    await disk.put("a.png", b"x", content_type="image/png")
    response = await client.get(await disk.download_link("a.png", filename="report.png"))
    assert response.headers["content-disposition"] == "attachment; filename=\"report.png\"; filename*=UTF-8''report.png"


async def test_content_disposition_unicode_filename(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    await disk.put("a.pdf", b"x", content_type="application/pdf")
    name = 'Résumé "final"\r\nX-Injected: 1; 東京.pdf'
    response = await client.get(await disk.download_link("a.pdf", filename=name))
    assert response.status_code == 200
    assert "x-injected" not in response.headers
    disposition = response.headers["content-disposition"]
    assert disposition == (
        'attachment; filename="R_sum_ _final___X-Injected_ 1_ __.pdf"; '
        "filename*=UTF-8''R%C3%A9sum%C3%A9%20%22final%22%0D%0AX-Injected%3A%201%3B%20%E6%9D%B1%E4%BA%AC.pdf"
    )


async def test_filename_cannot_be_changed_on_a_link(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    await disk.put("a.png", b"x", content_type="image/png")
    url = await disk.download_link("a.png", filename="a.png")
    assert (await client.get(_with_query(url, filename="a.html"))).status_code == 403
    assert (await client.get(_with_query(url, filename=None))).status_code == 403
    plain = await disk.download_link("a.png")
    assert (await client.get(_with_query(plain, filename="x.html"))).status_code == 403


async def test_head_returns_headers_only(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    await disk.put("a.txt", b"hello", content_type="text/plain")
    url = await disk.download_link("a.txt")
    response = await client.head(url)
    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["content-length"] == "5"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert (await client.head(_with_query(url, signature="x"))).status_code == 403


async def test_valid_link_to_a_missing_file_is_404(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    response = await client.get(await disk.download_link("gone.txt"))
    assert response.status_code == 404


# -- rejections ---------------------------------------------------------------------------------


async def _assert_forbidden(response: httpx.Response) -> None:
    assert response.status_code == 403
    assert response.json() == {"error": {"code": "forbidden", "message": "This link is invalid or has expired", "details": None}}


async def test_local_link_rejects_expired(disk: LocalDisk, client: httpx.AsyncClient, clock: Clock) -> None:
    await disk.put("a.txt", b"x")
    url = await disk.download_link("a.txt", expires_in=timedelta(seconds=60))
    clock.now += 59
    assert (await client.get(url)).status_code == 200
    clock.now += 1
    await _assert_forbidden(await client.get(url))
    upload = await disk.upload_link("a.txt", expires_in=timedelta(seconds=10), content_type="text/plain", max_bytes=10)
    clock.now += 10
    response = await client.put(upload.url, content=b"new", headers=upload.headers)
    await _assert_forbidden(response)
    assert await disk.read("a.txt") == b"x"


async def test_local_link_rejects_tampered(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    await disk.put("a.txt", b"x")
    url = await disk.download_link("a.txt")
    signature = dict(parse_qsl(urlsplit(url).query))["signature"]
    flipped = ("B" if signature[0] == "A" else "A") + signature[1:]
    expires = dict(parse_qsl(urlsplit(url).query))["expires"]
    for bad in (
        _with_query(url, signature=flipped),
        _with_query(url, signature=""),
        _with_query(url, signature=None),
        _with_query(url, signature="%%%é"),
        _with_query(url, expires=str(int(expires) + 1)),
        _with_query(url, expires=None),
        _with_query(url, expires="1e10"),
        _with_query(url, expires="-1"),
        _with_query(url, expires="9" * 40),
        url + "&signature=" + signature,  # a repeated parameter
    ):
        await _assert_forbidden(await client.get(bad))


async def test_upload_link_limits_cannot_be_changed(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    link = await disk.upload_link("a.txt", content_type="text/plain", max_bytes=3)
    for bad in (_with_query(link.url, max_bytes="1000"), _with_query(link.url, content_type="text/html")):
        response = await client.put(bad, content=b"hello", headers={"Content-Type": "text/html"})
        await _assert_forbidden(response)
    assert not await disk.exists("a.txt")


async def test_local_link_rejects_other_path(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    await disk.put("mine.txt", b"x")
    await disk.put("secret.txt", b"y")
    url = await disk.download_link("mine.txt")
    await _assert_forbidden(await client.get(_with_path(url, "/storage/local/secret.txt")))
    await _assert_forbidden(await client.get(_with_path(url, "/storage/other/mine.txt")))  # another disk
    await _assert_forbidden(await client.get(_with_path(url, "/storage/nope/mine.txt")))  # an unknown disk
    upload = await disk.upload_link("mine.txt", content_type="text/plain", max_bytes=10)
    response = await client.put(_with_path(upload.url, "/storage/local/secret.txt"), content=b"z", headers=upload.headers)
    await _assert_forbidden(response)
    assert await disk.read("secret.txt") == b"y"


async def test_paths_refused_by_clean_path_are_403(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    url = await disk.download_link("a.txt")
    query = urlsplit(url).query
    for raw in ("/storage/local/..%2fa.txt", "/storage/local/%252e%252e/a.txt", "/storage/local/a.txt.bast-tmp",
                "/storage/local/a%00.txt", "/storage/local//a.txt"):  # fmt: skip
        response = await client.get(f"{BASE}{raw}?{query}")
        await _assert_forbidden(response)
    # dot segments, which an HTTP client would normalise away, sent as a server would pass them on
    app = Starlette(routes=storage_routes({"local": disk}))
    for path in ("/storage/local/a/../a.txt", "/storage/local/./a.txt", "/storage/local/../local/a.txt"):
        sent = await _raw_request(app, "GET", path, query, [], [b""])
        assert sent[0]["status"] == 403


async def test_local_link_rejects_other_method(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    await disk.put("a.txt", b"x", content_type="text/plain")
    download = await disk.download_link("a.txt")
    response = await client.put(download, content=b"overwritten", headers={"Content-Type": "text/plain"})
    await _assert_forbidden(response)
    assert await disk.read("a.txt") == b"x"
    upload = await disk.upload_link("a.txt", content_type="text/plain", max_bytes=100)
    await _assert_forbidden(await client.get(upload.url))
    # the upload's query with the download's parameters dropped still names a PUT signature
    stripped = _with_query(upload.url, max_bytes=None, content_type=None)
    await _assert_forbidden(await client.get(stripped))


async def test_link_response_does_not_reveal_existence(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    await disk.put("exists.txt", b"x")
    there = await disk.download_link("exists.txt")
    missing = await disk.download_link("missing.txt")
    a = await client.get(_with_query(there, signature="AAAA"))
    b = await client.get(_with_query(missing, signature="AAAA"))
    assert (a.status_code, a.content) == (b.status_code, b.content) == (403, a.content)
    assert dict(a.headers) == dict(b.headers)
    assert b"exists" not in a.content and b"local" not in a.content
    upload_there = await disk.upload_link("exists.txt", content_type="text/plain", max_bytes=10)
    upload_missing = await disk.upload_link("missing.txt", content_type="text/plain", max_bytes=10)
    c = await client.put(_with_query(upload_there.url, signature="AAAA"), content=b"x", headers=upload_there.headers)
    d = await client.put(_with_query(upload_missing.url, signature="AAAA"), content=b"x", headers=upload_there.headers)
    assert (c.status_code, c.content, dict(c.headers)) == (d.status_code, d.content, dict(d.headers))
    assert c.content == a.content


async def test_disk_without_key_refuses_every_link(tmp_path: Path) -> None:
    keyed = LocalDisk("local", tmp_path, url=BASE, signing_key=KEY)
    keyless = LocalDisk("local", tmp_path, url=BASE, signing_key=None)
    await keyed.put("a.txt", b"x")
    app = Starlette(routes=storage_routes({"local": keyless}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as c:
        await _assert_forbidden(await c.get(await keyed.download_link("a.txt")))


# -- upload -------------------------------------------------------------------------------------


async def test_local_upload_link_works(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    link = await disk.upload_link("in/photo.png", content_type="image/png", max_bytes=1000)
    response = await client.put(link.url, content=b"\x89PNG data", headers=dict(link.headers))
    assert response.status_code == 200
    info = await disk.info("in/photo.png")
    assert (info.size, info.content_type) == (9, "image/png")
    assert await disk.read("in/photo.png") == b"\x89PNG data"


async def test_upload_streams_a_chunked_body(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    link = await disk.upload_link("big.bin", content_type="application/octet-stream", max_bytes=3 * 1024 * 1024)
    data = b"z" * (3 * 1024 * 1024)

    async def body() -> AsyncIterator[bytes]:
        for start in range(0, len(data), 65536):
            yield data[start : start + 65536]

    response = await client.put(link.url, content=body(), headers=dict(link.headers))
    assert response.status_code == 200
    assert await disk.read("big.bin") == data


async def test_upload_over_max_bytes_413(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    await disk.put("a.txt", b"previous", content_type="text/plain")
    link = await disk.upload_link("a.txt", content_type="text/plain", max_bytes=10)
    response = await client.put(link.url, content=b"x" * 11, headers=dict(link.headers))
    assert response.status_code == 413
    assert await disk.read("a.txt") == b"previous"
    exactly = await client.put(link.url, content=b"x" * 10, headers=dict(link.headers))
    assert exactly.status_code == 200


async def test_upload_over_max_bytes_without_content_length_413(
    disk: LocalDisk, client: httpx.AsyncClient, tmp_path: Path
) -> None:
    await disk.put("a.txt", b"previous", content_type="text/plain")
    link = await disk.upload_link("a.txt", content_type="text/plain", max_bytes=10)

    async def body() -> AsyncIterator[bytes]:  # chunked: the size is only known while streaming
        for _ in range(5):
            yield b"abcd"

    response = await client.put(link.url, content=body(), headers=dict(link.headers))
    assert response.status_code == 413
    assert await disk.read("a.txt") == b"previous"
    leftovers = [p.name for p in (tmp_path / "root").rglob("*") if p.name.endswith(".bast-tmp")]
    assert leftovers == []


async def test_upload_lying_content_length_is_still_capped(disk: LocalDisk) -> None:
    """A Content-Length under the cap with a longer body: the streamed count is what counts."""
    link = await disk.upload_link("a.txt", content_type="text/plain", max_bytes=4)
    app = Starlette(routes=storage_routes({"local": disk}))
    parts = urlsplit(link.url)
    headers = [(b"content-type", b"text/plain"), (b"content-length", b"3")]
    sent = await _raw_request(app, "PUT", parts.path, parts.query, headers, [b"abc", b"defgh"])
    assert sent[0]["status"] == 413
    assert not await disk.exists("a.txt")


async def test_upload_wrong_content_type_400(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    link = await disk.upload_link("a.png", content_type="image/png", max_bytes=100)
    for headers in ({"Content-Type": "text/html"}, {"Content-Type": "image/png; x=1"}, {}):
        response = await client.put(link.url, content=b"x", headers=headers)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "bad_request"
    assert not await disk.exists("a.png")


async def test_bad_signature_wins_over_bad_content_type_and_size(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    link = await disk.upload_link("a.png", content_type="image/png", max_bytes=1)
    response = await client.put(_with_query(link.url, signature="AAAA"), content=b"xx", headers={"Content-Type": "a/b"})
    await _assert_forbidden(response)


# -- the app serves routes modules add ----------------------------------------------------------


@pytest.mark.usefixtures("fresh_process")
async def test_app_serves_routes_a_module_installs(monkeypatch: pytest.MonkeyPatch) -> None:
    async def hello(request: Request) -> PlainTextResponse:
        return PlainTextResponse("hello")

    original = type(mail_module.MODULE).install

    def install(self: Any, app: Bast, hooks: Hooks) -> None:
        original(self, app, hooks)
        hooks.routes = (*hooks.routes, Route("/storage/{disk}/{path:path}", hello, methods=["GET"]))

    monkeypatch.setattr(type(mail_module.MODULE), "install", install)
    app = Bast(features=["mail"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as c:
        response = await c.get("/storage/local/a.txt")  # no credentials, no organization header
    assert response.status_code == 200 and response.text == "hello"


async def test_link_to_a_path_escaping_through_a_symlink_is_refused(
    disk: LocalDisk, client: httpx.AsyncClient, tmp_path: Path
) -> None:
    import os

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")
    (tmp_path / "root" / "files").mkdir(parents=True)
    os.symlink(outside, tmp_path / "root" / "files" / "link")
    download = await client.get(await disk.download_link("link/secret.txt"))
    assert download.status_code == 404 and b"secret" not in download.content
    upload = await disk.upload_link("link/new.txt", content_type="text/plain", max_bytes=10)
    response = await client.put(upload.url, content=b"x", headers=dict(upload.headers))
    await _assert_forbidden(response)
    assert not (outside / "new.txt").exists()


# -- fix round 1 --------------------------------------------------------------------------------


def _store_type_directly(root: Path, path: str, content_type: str) -> None:
    """Write a sidecar by hand: a content type `check_content_type` would refuse, as an older or
    hand-edited disk root could hold."""
    import hashlib
    import json

    meta = root / "meta" / (hashlib.sha256(path.encode()).hexdigest() + ".json")
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text(json.dumps({"content_type": content_type}))


@pytest.mark.parametrize(
    "content_type",
    ["image/png;,text/html", "video/mp4; x=1, text/html", "text/plain;a=b,text/html", 'text/plain; a="x,text/html"',
     "text/html,image/png", "image/png\r\nX: y", "image/png; charset=utf-8,text/html", "nonsense"],
)  # fmt: skip
async def test_stored_type_with_a_list_or_garbage_is_never_inline_html(
    disk: LocalDisk, client: httpx.AsyncClient, tmp_path: Path, content_type: str
) -> None:
    await disk.put("x.bin", b"<script>alert(1)</script>")
    _store_type_directly(tmp_path / "root", "x.bin", content_type)
    response = await client.get(await disk.download_link("x.bin"))
    assert response.status_code == 200
    served = response.headers["content-type"]
    assert "html" not in served and "," not in served
    assert served == "application/octet-stream"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize(
    ("stored", "served"),
    [("image/png", "image/png"), ("IMAGE/PNG", "image/png"), ("text/plain; charset=utf-8", "text/plain; charset=utf-8"),
     ("text/plain;charset=UTF-8", "text/plain; charset=utf-8"), ("text/plain; format=flowed; charset=utf-8",
     "text/plain; charset=utf-8"), ("image/png; foo=bar", "image/png"), ("application/pdf; charset=utf-8", "application/pdf"),
     ("text/plain; charset=utf-8xé", "application/octet-stream")],
)  # fmt: skip
async def test_download_content_type_is_normalised(
    disk: LocalDisk, client: httpx.AsyncClient, tmp_path: Path, stored: str, served: str
) -> None:
    await disk.put("f", b"x")
    _store_type_directly(tmp_path / "root", "f", stored)
    response = await client.get(await disk.download_link("f"))
    assert response.headers["content-type"] == served
    inline = served != "application/octet-stream"
    assert ("content-disposition" not in response.headers) == inline


@pytest.mark.parametrize("path", ["dir", "dir/a.txt/b"])
async def test_upload_onto_a_directory_or_under_a_file_is_409(
    disk: LocalDisk, client: httpx.AsyncClient, tmp_path: Path, path: str
) -> None:
    await disk.put("dir/a.txt", b"x")
    link = await disk.upload_link(path, content_type="text/plain", max_bytes=10)
    response = await client.put(link.url, content=b"new", headers=dict(link.headers))
    assert response.status_code == 409
    assert response.json() == {
        "error": {"code": "conflict", "message": "Another file or folder is in the way of this upload", "details": None}
    }
    assert b"dir" not in response.content
    assert await disk.read("dir/a.txt") == b"x"
    assert not await disk.exists(path)
    leftovers = [p.name for p in (tmp_path / "root").rglob("*") if p.name.endswith(".bast-tmp")]
    assert leftovers == []


async def test_expires_with_leading_zeros_is_403(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    await disk.put("a.txt", b"x")
    url = await disk.download_link("a.txt")
    expires = dict(parse_qsl(urlsplit(url).query))["expires"]
    await _assert_forbidden(await client.get(_with_query(url, expires="0" + expires)))


async def test_client_disconnect_mid_upload_stores_nothing(disk: LocalDisk, tmp_path: Path) -> None:
    await disk.put("a.txt", b"previous", content_type="text/plain")
    link = await disk.upload_link("a.txt", content_type="text/plain", max_bytes=100)
    app = Starlette(routes=storage_routes({"local": disk}))
    parts = urlsplit(link.url)
    # one chunk with more to come, then the client goes away
    messages: list[dict[str, Any]] = [{"type": "http.request", "body": b"abc", "more_body": True}, {"type": "http.disconnect"}]
    out: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return messages.pop(0)

    async def send(message: dict[str, Any]) -> None:
        out.append(message)

    scope = {
        "type": "http", "method": "PUT", "path": parts.path, "raw_path": parts.path.encode(),
        "query_string": parts.query.encode(), "headers": [(b"content-type", b"text/plain")], "scheme": "http",
        "server": ("testserver", 80), "client": ("1.2.3.4", 1), "root_path": "", "http_version": "1.1",
        "asgi": {"version": "3.0"},
    }  # fmt: skip
    await app(scope, receive, send)  # pyright: ignore[reportArgumentType]
    assert await disk.read("a.txt") == b"previous"
    assert (await disk.info("a.txt")).content_type == "text/plain"
    leftovers = [p.name for p in (tmp_path / "root").rglob("*") if p.name.endswith(".bast-tmp")]
    assert leftovers == []


# -- fix round 2 --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stored", "served"),
    [("text/plain; charset=utf-7", "text/plain"), ("text/plain; charset=x-user-defined", "text/plain"),
     ("text/plain; charset=a`b|c~d%e*f", "text/plain"), ("text/plain; charset=UTF-8", "text/plain; charset=utf-8"),
     ("text/plain; charset=US-ASCII", "text/plain; charset=us-ascii"), ("text/plain; charset=utf-16le",
     "text/plain; charset=utf-16le")],
)  # fmt: skip
async def test_only_allowlisted_charsets_are_sent(
    disk: LocalDisk, client: httpx.AsyncClient, stored: str, served: str
) -> None:
    await disk.put("f.txt", b"x", content_type=stored)
    response = await client.get(await disk.download_link("f.txt"))
    assert response.headers["content-type"] == served


def test_content_type_length_is_capped() -> None:
    from bast.storage.base import check_content_type

    check_content_type("a/" + "b" * 253)  # 255 characters
    with pytest.raises(ValueError):
        check_content_type("a/" + "b" * 254)  # 256 characters


async def test_a_second_upload_to_a_path_in_flight_is_a_conflict(disk: LocalDisk, client: httpx.AsyncClient, tmp_path: Path) -> None:
    import asyncio

    link = await disk.upload_link("busy.txt", content_type="text/plain", max_bytes=100)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_body() -> AsyncIterator[bytes]:
        yield b"first "
        started.set()
        await release.wait()
        yield b"upload"

    first = asyncio.create_task(client.put(link.url, content=slow_body(), headers=dict(link.headers)))
    await asyncio.wait_for(started.wait(), 5)
    second = await client.put(link.url, content=b"second", headers=dict(link.headers))
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "conflict"
    release.set()
    assert (await first).status_code == 200
    assert await disk.read("busy.txt") == b"first upload"
    leftovers = [p.name for p in (tmp_path / "root").rglob("*") if p.name.endswith(".bast-tmp")]
    assert leftovers == []
    again = await client.put(link.url, content=b"later", headers=dict(link.headers))  # free once the first is done
    assert again.status_code == 200 and await disk.read("busy.txt") == b"later"


SANDBOX = "sandbox; default-src 'none'"


@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_downloads_are_never_cached(disk: LocalDisk, client: httpx.AsyncClient, method: str) -> None:
    await disk.put("a.txt", b"hello", content_type="text/plain")
    response = await client.request(method, await disk.download_link("a.txt"))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize(
    "content_type", ["image/png", "text/plain", "text/html", "image/svg+xml", "video/mp4", "application/json", None]
)
@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_downloads_are_sandboxed_except_pdf(
    disk: LocalDisk, client: httpx.AsyncClient, content_type: str | None, method: str
) -> None:
    await disk.put("f", b"x", content_type=content_type)
    response = await client.request(method, await disk.download_link("f"))
    assert response.headers["content-security-policy"] == SANDBOX


async def test_a_pdf_download_is_not_sandboxed(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    """Browsers' PDF viewers do not run in a sandboxed document, so a PDF would not display."""
    await disk.put("a.pdf", b"%PDF-1.4", content_type="application/pdf")
    for named in (None, "a.pdf"):
        response = await client.get(await disk.download_link("a.pdf", filename=named))
        assert "content-security-policy" not in response.headers


async def test_a_file_replaced_mid_download_is_sent_whole_and_consistent(
    disk: LocalDisk, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route opens the file once and takes the size from that handle, so a put that replaces the
    file between the headers and the body changes neither the length nor the bytes sent."""
    from bast.storage import routes

    original = b"the original content, longer than the replacement"
    await disk.put("doc.txt", original, content_type="text/plain")
    url = await disk.download_link("doc.txt")
    real = routes.response_content_type

    def replace_then_answer(stored: str | None) -> str:
        target = disk._root / "files" / "doc.txt"  # pyright: ignore[reportPrivateUsage]
        temp = target.with_name("replacement")
        temp.write_bytes(b"short")
        temp.replace(target)  # what a put does: a new file renamed over the old one
        return real(stored)

    monkeypatch.setattr(routes, "response_content_type", replace_then_answer)
    response = await client.get(url)
    assert response.status_code == 200
    assert response.headers["content-length"] == str(len(original))
    assert response.content == original


async def test_keyless_link_error_quotes_the_disk_name(tmp_path: Path) -> None:
    disk = LocalDisk("m", tmp_path, url=BASE, signing_key=None)
    with pytest.raises(ConfigurationError, match="disk 'm'"):
        await disk.download_link("a.txt")


async def test_a_stalled_upload_ends_at_the_links_expiry(disk: LocalDisk, client: httpx.AsyncClient, tmp_path: Path) -> None:
    import asyncio
    import time

    link = await disk.upload_link("slow.txt", content_type="text/plain", max_bytes=100, expires_in=timedelta(seconds=1))
    never = asyncio.Event()

    async def stalled() -> AsyncIterator[bytes]:
        yield b"partial "
        await never.wait()  # the client stops sending
        yield b"never"

    started = time.monotonic()
    response = await asyncio.wait_for(client.put(link.url, content=stalled(), headers=dict(link.headers)), 10)
    assert response.status_code == 408
    assert response.json()["error"]["code"] == "request_timeout"
    assert time.monotonic() - started < 5
    assert not await disk.exists("slow.txt")
    assert [p.name for p in (tmp_path / "root").rglob("*") if p.name.endswith(".bast-tmp")] == []
    fresh = await disk.upload_link("slow.txt", content_type="text/plain", max_bytes=100)
    assert (await client.put(fresh.url, content=b"done", headers=dict(fresh.headers))).status_code == 200
    assert await disk.read("slow.txt") == b"done"



async def test_every_route_response_sends_nosniff_and_no_store(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    await disk.put("a.txt", b"hello", content_type="text/plain")
    download = await disk.download_link("a.txt")
    upload = await disk.upload_link("u.txt", content_type="text/plain", max_bytes=3)
    responses = [
        await client.get(download),                                                       # 200
        await client.head(download),                                                      # 200
        await client.get(_with_query(download, signature="bad")),                         # 403
        await client.get(await disk.download_link("missing.txt")),                        # 404
        await client.put(upload.url, content=b"ok", headers=dict(upload.headers)),        # 200
        await client.put(upload.url, content=b"x", headers={"Content-Type": "text/html"}),  # 400
        await client.put(upload.url, content=b"too long", headers=dict(upload.headers)),  # 413
        await client.get("/storage/nope/a.txt?expires=1&signature=x"),                    # 403, unknown disk
    ]
    responses.append(await client.post(download))                                        # 405
    responses.append(await client.delete(download))                                      # 405
    assert responses[-1].headers["allow"] == "GET, HEAD, PUT"
    unreadable = disk._root / "files" / "a.txt"  # pyright: ignore[reportPrivateUsage]
    unreadable.chmod(0)
    try:
        responses.append(await client.get(download))                                     # 500, an OSError
    finally:
        unreadable.chmod(0o644)
    locked = disk._root / "files"  # pyright: ignore[reportPrivateUsage]
    locked.chmod(0o500)
    try:
        writable = await disk.upload_link("locked.txt", content_type="text/plain", max_bytes=3)
        responses.append(await client.put(writable.url, content=b"ok", headers=dict(writable.headers)))  # 500
    finally:
        locked.chmod(0o755)
    assert [r.status_code for r in responses] == [200, 200, 403, 404, 200, 400, 413, 403, 405, 405, 500, 500]
    for failed in responses[-2:]:
        assert failed.json() == {"error": {"code": "internal_error", "message": "The file could not be read or written", "details": None}}
        assert "a.txt" not in failed.text and "locked" not in failed.text and "Errno" not in failed.text
    for response in responses:
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["cache-control"] == "private, no-store"


async def test_a_put_failing_after_its_temp_files_are_written_leaves_none(
    disk: LocalDisk, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = await disk.upload_link("late.txt", content_type="text/plain", max_bytes=100)
    await disk.put("seed.txt", b"seed", content_type="text/plain")
    root = disk._root  # pyright: ignore[reportPrivateUsage]

    def everything() -> set[str]:
        return {str(found.relative_to(root)) for found in root.rglob("*")}

    before = everything()

    def refuse(*args: object) -> None:  # the content and sidecar temp files exist by now
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(LocalDisk, "_commit", staticmethod(refuse))
        failed = await client.put(link.url, content=b"first", headers=dict(link.headers))
    assert failed.status_code == 500
    assert "disk full" not in failed.text
    assert everything() == before  # both temp files were removed
    assert not await disk.exists("late.txt")

    retried = await client.put(link.url, content=b"second", headers=dict(link.headers))
    assert retried.status_code == 200
    assert await disk.read("late.txt") == b"second"


@pytest.mark.skipif(os.geteuid() == 0, reason="chmod does not stop root writing, so the upload would not fail")
async def test_a_failed_upload_leaves_no_file_and_the_link_works_again(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    link = await disk.upload_link("retry.txt", content_type="text/plain", max_bytes=100)
    await disk.put("seed.txt", b"seed", content_type="text/plain")  # creates the disk's `files` directory
    root = disk._root  # pyright: ignore[reportPrivateUsage]

    def everything() -> set[str]:
        return {str(found.relative_to(root)) for found in root.rglob("*")}

    before = everything()
    locked = root / "files"
    locked.chmod(0o500)
    try:
        failed = await client.put(link.url, content=b"first", headers=dict(link.headers))
    finally:
        locked.chmod(0o755)
    assert failed.status_code == 500
    assert everything() == before  # no temp file (or anything else) left behind
    assert not await disk.exists("retry.txt")

    retried = await client.put(link.url, content=b"second", headers=dict(link.headers))
    assert retried.status_code == 200  # the path was not left "in flight"
    assert await disk.read("retry.txt") == b"second"


async def test_the_path_is_free_again_after_a_413(disk: LocalDisk, client: httpx.AsyncClient) -> None:
    link = await disk.upload_link("p.txt", content_type="text/plain", max_bytes=3)

    async def chunked(body: bytes) -> AsyncIterator[bytes]:
        yield body

    assert (await client.put(link.url, content=chunked(b"far too long"), headers=dict(link.headers))).status_code == 413
    assert (await client.put(link.url, content=b"ok", headers=dict(link.headers))).status_code == 200
    assert await disk.read("p.txt") == b"ok"


async def test_the_path_is_free_again_after_a_client_disconnect(disk: LocalDisk) -> None:
    link = await disk.upload_link("d.txt", content_type="text/plain", max_bytes=100)
    parts = urlsplit(link.url)
    app = Starlette(routes=storage_routes({"local": disk}))  # one app: one list of uploads in flight
    messages: list[dict[str, Any]] = [{"type": "http.request", "body": b"abc", "more_body": True}, {"type": "http.disconnect"}]

    async def receive() -> dict[str, Any]:
        return messages.pop(0)

    async def send(message: dict[str, Any]) -> None:
        return None

    scope = {
        "type": "http", "method": "PUT", "path": parts.path, "raw_path": parts.path.encode(),
        "query_string": parts.query.encode(), "headers": [(b"content-type", b"text/plain")], "scheme": "http",
        "server": ("testserver", 80), "client": ("1.2.3.4", 1), "root_path": "", "http_version": "1.1",
        "asgi": {"version": "3.0"},
    }  # fmt: skip
    await app(scope, receive, send)  # pyright: ignore[reportArgumentType]
    assert not await disk.exists("d.txt")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as again:
        response = await again.put(link.url, content=b"whole", headers=dict(link.headers))
    assert response.status_code == 200 and await disk.read("d.txt") == b"whole"
