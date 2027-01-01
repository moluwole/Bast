"""Client ID Metadata Documents: the client's `client_id` is a URL, its document says who it is."""

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from typing import Any

import httpx
import pytest

from bast.oauth import clients
from bast.oauth.clients import ClientDocument, ClientRefused, load_client, set_fetch

URL = "https://c.example/doc"
LIMIT = 64 * 1024


def _document(**changes: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "client_id": URL,
        "client_name": "Example client",
        "redirect_uris": ["https://c.example/callback", "http://127.0.0.1:3000/cb"],
    }
    for key, value in changes.items():
        if value is ...:
            doc.pop(key)
        else:
            doc[key] = value
    return doc


class Stub:
    """A fetch that answers with a fixed response and counts its calls."""

    def __init__(self, status: int = 200, body: bytes | None = None, headers: Mapping[str, str] | None = None):
        self.status = status
        self.body = json.dumps(_document()).encode() if body is None else body
        self.headers = dict(headers or {})
        self.calls: list[str] = []

    async def __call__(self, url: str) -> tuple[int, Mapping[str, str], bytes]:
        self.calls.append(url)
        return self.status, self.headers, self.body


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:  # pyright: ignore[reportUnusedFunction]
    clients.clear_cache()
    yield
    set_fetch(None)
    clients.clear_cache()
    clients.close_lookups()


async def test_valid_document() -> None:
    stub = Stub()
    set_fetch(stub)
    doc = await load_client(URL)
    assert doc == ClientDocument(
        client_id=URL,
        client_name="Example client",
        redirect_uris=("https://c.example/callback", "http://127.0.0.1:3000/cb"),
    )
    assert stub.calls == [URL]


async def test_long_name_is_cut() -> None:
    set_fetch(Stub(body=json.dumps(_document(client_name="n" * 500)).encode()))
    assert (await load_client(URL)).client_name == "n" * 200


@pytest.mark.parametrize(
    "client_id",
    [
        "http://c.example/doc",
        "https://c.example",
        "https://c.example/",
        "https://u@c.example/doc",
        "https://u:p@c.example/doc",
        "https://c.example/doc#x",
        "https://c.example/doc#",
        "https://203.0.113.5/doc",
        "https://[2001:db8::1]/doc",
        "https://c.example/" + "a" * 2048,
        "https://c.example:99999/doc",
        "https:///doc",
        "https://c.example/d oc",
        "https://c.example/doc\n",
        "",
        "https://c.example/x/../doc",
        "https://c.example/./doc",
        "https://c.example/doc/..",
        "https://c.example/doc/.",
        "https://c.example/x/%2e%2e/doc",
        "https://c.example/x/%2E%2e/doc",
        "https://c.example/x/.%2E/doc",
        "https://c.example/%2e/doc",
        "https://c.example/x/..?q=1",
        "https://c.example/d\\oc",
        "https://c.example\\x/doc",
        "https://evil.example\\@c.example/doc",
    ],
)
async def test_client_id_shapes_refused(client_id: str) -> None:
    stub = Stub()
    set_fetch(stub)
    with pytest.raises(ClientRefused) as refused:
        await load_client(client_id)
    assert refused.value.code == "invalid_client"
    assert stub.calls == []


async def test_dots_inside_segments_accepted() -> None:
    url = "https://c.example/.well-known/x..y/doc.json"
    set_fetch(Stub(body=json.dumps(_document(client_id=url)).encode()))
    assert (await load_client(url)).client_id == url


async def test_long_client_id_at_the_limit_accepted() -> None:
    url = URL + "a" * (2048 - len(URL))
    assert len(url) == 2048
    set_fetch(Stub(body=json.dumps(_document(client_id=url)).encode()))
    assert (await load_client(url)).client_id == url


@pytest.mark.parametrize(
    "stub",
    [
        pytest.param(Stub(body=json.dumps(_document(client_id=URL + "/")).encode()), id="client_id trailing slash"),
        pytest.param(Stub(body=json.dumps(_document(client_name=...)).encode()), id="no client_name"),
        pytest.param(Stub(body=json.dumps(_document(client_name="")).encode()), id="empty client_name"),
        pytest.param(Stub(body=json.dumps(_document(client_name=7)).encode()), id="client_name not a string"),
        pytest.param(Stub(body=json.dumps(_document(redirect_uris=[])).encode()), id="empty redirect_uris"),
        pytest.param(Stub(body=json.dumps(_document(redirect_uris=...)).encode()), id="no redirect_uris"),
        pytest.param(Stub(body=json.dumps(_document(redirect_uris="https://c.example/cb")).encode()), id="uris str"),
        pytest.param(Stub(body=json.dumps(_document(redirect_uris=["/cb"])).encode()), id="relative uri"),
        pytest.param(Stub(body=json.dumps(_document(redirect_uris=[7])).encode()), id="uri not a string"),
        pytest.param(
            Stub(body=json.dumps(_document(token_endpoint_auth_method="client_secret_basic")).encode()),
            id="client secret auth",
        ),
        pytest.param(Stub(body=b"not json"), id="not json"),
        pytest.param(Stub(body=b"[" * 60000), id="deeply nested"),
        pytest.param(Stub(body=b"1" * 5000), id="huge number"),
        pytest.param(Stub(body=b"\xff\xfe"), id="not utf-8"),
        pytest.param(Stub(body=json.dumps([_document()]).encode()), id="a list"),
        pytest.param(Stub(status=302), id="302"),
        pytest.param(Stub(status=404), id="404"),
        pytest.param(Stub(body=json.dumps(_document()).encode().ljust(LIMIT + 1)), id="64 KiB + 1"),
    ],
)
async def test_document_mismatch_refused(stub: Stub) -> None:
    set_fetch(stub)
    with pytest.raises(ClientRefused) as refused:
        await load_client(URL)
    assert refused.value.code == "invalid_client"


async def test_explicit_none_auth_method_accepted() -> None:
    set_fetch(Stub(body=json.dumps(_document(token_endpoint_auth_method="none")).encode()))
    assert (await load_client(URL)).client_id == URL


@pytest.mark.parametrize(
    "methods",
    [
        pytest.param({"token_endpoint_auth_method": "private_key_jwt", "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"]}, id="chatgpt"),
        pytest.param({"token_endpoint_auth_methods_supported": ["none"]}, id="list only"),
        pytest.param({"token_endpoint_auth_methods_supported": ["tls_client_auth", "none"]}, id="none is not first"),
    ],
)
async def test_a_client_whose_methods_include_none_is_accepted(methods: dict[str, Any]) -> None:
    """The list decides when a document has one: Bast uses `none`, whatever the client would prefer."""
    set_fetch(Stub(body=json.dumps(_document(**methods)).encode()))
    assert (await load_client(URL)).client_id == URL


@pytest.mark.parametrize(
    "methods",
    [
        pytest.param({"token_endpoint_auth_method": "none", "token_endpoint_auth_methods_supported": ["private_key_jwt"]}, id="the list wins"),
        pytest.param({"token_endpoint_auth_methods_supported": []}, id="empty"),
        pytest.param({"token_endpoint_auth_methods_supported": "none"}, id="not a list"),
    ],
)
async def test_a_client_whose_methods_leave_none_out_is_refused(methods: dict[str, Any]) -> None:
    set_fetch(Stub(body=json.dumps(_document(**methods)).encode()))
    with pytest.raises(ClientRefused) as refused:
        await load_client(URL)
    assert refused.value.code == "invalid_client"


@pytest.mark.parametrize("name", ["Chat\x00GPT", "Chat\nGPT", "Chat\x85GPT", "Chat\ud800GPT", "ChatGPT\u202e)moc.tpgtahc(", "Chat\u2066GPT", "a\u2028b", "\u200b", " \u2800\u200d ", "\u3164", "\u115f\u1160\uffa0"])
async def test_a_name_that_could_not_be_shown_as_written_is_refused(name: str) -> None:
    """Control and text-direction characters: they would break the audit label or reorder the host beside the name."""
    set_fetch(Stub(body=json.dumps(_document(client_name=name)).encode()))
    with pytest.raises(ClientRefused) as refused:
        await load_client(URL)
    assert refused.value.code == "invalid_client"


async def test_a_name_in_any_script_is_accepted() -> None:
    name = "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645 \u65e5\u672c \U0001f469\u200d\U0001f4bb"  # joiners belong to the text
    set_fetch(Stub(body=json.dumps(_document(client_name=name)).encode()))
    assert (await load_client(URL)).client_name == name


@pytest.mark.parametrize(
    "host",
    ["2130706433", "127.1", "0x7f.1", "0x7f000001", "0x", "017.0.0.1", "1.2.3", "1.2.3.4.", "256.1.1.1", "a.example.7", "[::ffff:1.2.3.4]", "[::ffff:102:304]", "[0:0:0:0:0:0:0:1]", "[2001:DB8::1]", "[2001:db8:0:0::1]"],
)
async def test_a_numeric_host_a_browser_would_rewrite_is_refused(host: str) -> None:
    """The consent page shows the host as written, so it must be the one the browser goes to."""
    set_fetch(Stub(body=json.dumps(_document(redirect_uris=[f"https://{host}/cb"])).encode()))
    with pytest.raises(ClientRefused):
        await load_client(URL)


@pytest.mark.parametrize("host", ["93.184.216.34", "[2001:db8::1]", "[::1]", "1.example", "0x7f.example", "7a"])
async def test_a_canonical_address_or_a_name_with_digits_is_accepted(host: str) -> None:
    set_fetch(Stub(body=json.dumps(_document(redirect_uris=[f"https://{host}/cb"])).encode()))
    assert (await load_client(URL)).redirect_uris == (f"https://{host}/cb",)


LOOPBACK = ("http://localhost/callback", "http://127.0.0.1:8080/cb?mode=x", "http://[::1]/callback")


@pytest.mark.parametrize(
    "sent",
    ["http://localhost/callback", "http://localhost:3118/callback", "http://127.0.0.1:50000/cb?mode=x", "http://127.0.0.1/cb?mode=x", "http://[::1]:9/callback"],
)
async def test_a_loopback_redirect_is_listed_whatever_its_port(sent: str) -> None:
    """RFC 8252 section 7.3: an app on the person's machine listens on a port the system gave it."""
    assert ClientDocument(URL, "Claude Code", LOOPBACK).lists(sent)


@pytest.mark.parametrize(
    "sent",
    [
        "http://localhost:3118/other",
        "http://localhost:3118/callback?x=1",
        "http://localhost:3118/callback#x",
        "https://localhost:3118/callback",
        "http://127.0.0.1:3118/callback",  # listed for localhost, not for this host
        "http://localhost:3118@evil.example/callback",
        "http://user@localhost:3118/callback",
        "http://user:secret@localhost/callback",
        "http://localhost:0/callback",
        "http://localhost:99999/callback",
        "http://localhost:/callback",
        "http://localhost.evil.example:3118/callback",
        "http://LOCALHOST:3118/callback",
    ],
)
async def test_only_the_port_of_a_loopback_redirect_may_differ(sent: str) -> None:
    assert not ClientDocument(URL, "Claude Code", LOOPBACK).lists(sent)


async def test_the_port_of_any_other_redirect_must_match() -> None:
    client = ClientDocument(URL, "Example", ("https://client.example/cb", "https://localhost/cb"))
    assert client.lists("https://client.example/cb")
    assert not client.lists("https://client.example:8443/cb")
    assert not client.lists("https://localhost:8443/cb")


async def test_document_at_the_limit_accepted() -> None:
    set_fetch(Stub(body=json.dumps(_document()).encode().ljust(LIMIT)))
    assert (await load_client(URL)).client_id == URL


async def test_cached() -> None:
    stub = Stub()
    set_fetch(stub)
    first = await load_client(URL)
    assert await load_client(URL) == first
    assert len(stub.calls) == 1


@pytest.mark.parametrize("cache_control", ["max-age=0", "no-store", "no-cache, max-age=600"])
async def test_not_cached_when_told(cache_control: str) -> None:
    stub = Stub(headers={"Cache-Control": cache_control})
    set_fetch(stub)
    await load_client(URL)
    await load_client(URL)
    assert len(stub.calls) == 2


def test_cache_lifetime() -> None:
    assert clients.cache_seconds({}) == 300
    assert clients.cache_seconds({"cache-control": "public"}) == 300
    assert clients.cache_seconds({"Cache-Control": "public, max-age=60"}) == 60
    assert clients.cache_seconds({"cache-control": "max-age=99999"}) == 3600
    assert clients.cache_seconds({"cache-control": "max-age=0"}) == 0
    assert clients.cache_seconds({"cache-control": "no-store"}) == 0


async def test_huge_max_age_clamped() -> None:
    huge = {"Cache-Control": "max-age=" + "9" * 5000}
    assert clients.cache_seconds(huge) == clients.MAX_CACHE_SECONDS
    stub = Stub(headers=huge)
    set_fetch(stub)
    first = await load_client(URL)
    assert await load_client(URL) == first
    assert len(stub.calls) == 1
    expires, _ = clients._cache[URL]  # pyright: ignore[reportPrivateUsage]
    assert expires <= clients._now() + clients.MAX_CACHE_SECONDS  # pyright: ignore[reportPrivateUsage]


async def test_cache_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(clients, "_now", lambda: now[0])
    stub = Stub(headers={"cache-control": "max-age=60"})
    set_fetch(stub)
    await load_client(URL)
    now[0] += 59
    await load_client(URL)
    assert len(stub.calls) == 1
    now[0] += 2
    await load_client(URL)
    assert len(stub.calls) == 2


async def test_cache_is_bounded() -> None:
    async def fetch(url: str) -> tuple[int, Mapping[str, str], bytes]:
        return 200, {}, json.dumps(_document(client_id=url)).encode()

    set_fetch(fetch)
    for n in range(clients.CACHE_SIZE + 1):
        await load_client(f"https://c.example/doc/{n}")
    assert len(clients._cache) == clients.CACHE_SIZE  # pyright: ignore[reportPrivateUsage]
    assert "https://c.example/doc/0" not in clients._cache  # pyright: ignore[reportPrivateUsage]
    assert f"https://c.example/doc/{clients.CACHE_SIZE}" in clients._cache  # pyright: ignore[reportPrivateUsage]


async def test_refusals_are_not_cached() -> None:
    stub = Stub(status=500)
    set_fetch(stub)
    for _ in range(2):
        with pytest.raises(ClientRefused):
            await load_client(URL)
    assert len(stub.calls) == 2


# The real fetch: the address guard and the pinned connection. `_resolve` is stubbed and the transport is a
# MockTransport, so nothing touches the network.


class Transport:
    """Records the requests the real fetch sends and answers each with `respond`."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.respond: Callable[[httpx.Request], httpx.Response] = lambda request: httpx.Response(
            200, json=_document()
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.respond(request)


def _resolver(*addresses: str) -> Any:
    async def resolve(host: str) -> list[str]:
        return list(addresses)

    return resolve


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> Transport:
    recorder = Transport()
    monkeypatch.setattr(clients, "_transport", httpx.MockTransport(recorder))
    return recorder


@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],
        ["10.0.0.1"],
        ["172.16.0.1"],
        ["192.168.1.1"],
        ["100.64.0.1"],
        ["169.254.169.254"],
        ["0.0.0.0"],
        ["224.0.0.1"],
        ["240.0.0.1"],
        ["255.255.255.255"],
        ["::1"],
        ["::"],
        ["fc00::1"],
        ["fe80::1"],
        ["fe80::1%en0"],
        ["ff02::1"],
        ["::ffff:10.0.0.1"],
        ["::ffff:127.0.0.1"],
        ["::a00:1"],
        ["64:ff9b::a00:1"],
        ["2002:a00:1::1"],
        ["2002:5db8:d822::1"],
        ["2001:0:4136:e378:8000:63bf:3fff:fdd2"],
        ["2001:db8::1"],
        ["93.184.216.34", "10.0.0.1"],
        ["2606:4700::1", "::1"],
        ["not an address"],
        [],
    ],
)
async def test_private_addresses_refused(
    monkeypatch: pytest.MonkeyPatch, transport: Transport, addresses: list[str]
) -> None:
    monkeypatch.setattr(clients, "_resolve", _resolver(*addresses))
    with pytest.raises(ClientRefused) as refused:
        await load_client(URL)
    assert refused.value.code == "invalid_client"
    assert transport.requests == []


@pytest.mark.parametrize("address", ["93.184.216.34", "2606:4700::1", "::ffff:93.184.216.34"])
def test_public_addresses_allowed(address: str) -> None:
    assert clients.is_public_address(address)


async def test_connects_to_the_vetted_address(monkeypatch: pytest.MonkeyPatch, transport: Transport) -> None:
    url = URL + "?v=1"
    transport.respond = lambda request: httpx.Response(200, json=_document(client_id=url))
    monkeypatch.setattr(clients, "_resolve", _resolver("93.184.216.34", "93.184.216.35"))
    assert (await load_client(url)).client_id == url
    (request,) = transport.requests
    assert request.url.host == "93.184.216.34"
    assert request.url.scheme == "https"
    assert request.url.raw_path == b"/doc?v=1"
    assert request.headers["host"] == "c.example"
    assert request.extensions["sni_hostname"] == "c.example"


async def test_ipv6_address_and_port_kept(monkeypatch: pytest.MonkeyPatch, transport: Transport) -> None:
    url = "https://c.example:8443/doc"
    transport.respond = lambda request: httpx.Response(200, json=_document(client_id=url))
    monkeypatch.setattr(clients, "_resolve", _resolver("2606:4700::1"))
    assert (await load_client(url)).client_id == url
    (request,) = transport.requests
    assert request.url.host == "2606:4700::1"
    assert request.url.port == 8443
    assert request.headers["host"] == "c.example:8443"
    assert request.extensions["sni_hostname"] == "c.example"


async def test_real_fetch_reads_the_document(monkeypatch: pytest.MonkeyPatch, transport: Transport) -> None:
    monkeypatch.setattr(clients, "_resolve", _resolver("93.184.216.34"))
    assert (await load_client(URL)).client_name == "Example client"


class _Stream(httpx.AsyncByteStream):
    def __init__(self, body: bytes):
        self.body = body

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.body


@pytest.mark.parametrize(
    ("status", "headers", "body"),
    [
        pytest.param(302, {"Location": "http://169.254.169.254/"}, b"", id="redirect"),
        pytest.param(404, {}, b"", id="404"),
        pytest.param(200, {}, json.dumps(_document()).encode().ljust(LIMIT + 1), id="too big"),
        pytest.param(200, {"Content-Length": "10"}, b"x" * (LIMIT * 4), id="lying length"),
        pytest.param(200, {"Content-Encoding": "gzip"}, json.dumps(_document()).encode(), id="encoded"),
    ],
)
async def test_real_fetch_refusals(
    monkeypatch: pytest.MonkeyPatch, transport: Transport, status: int, headers: dict[str, str], body: bytes
) -> None:
    transport.respond = lambda request: httpx.Response(status, headers=headers, stream=_Stream(body))
    monkeypatch.setattr(clients, "_resolve", _resolver("93.184.216.34"))
    with pytest.raises(ClientRefused):
        await load_client(URL)
    assert len(transport.requests) == 1


async def test_streamed_body_stops_past_the_limit(monkeypatch: pytest.MonkeyPatch, transport: Transport) -> None:
    pulled: list[int] = []

    async def chunks() -> AsyncIterator[bytes]:
        for n in range(1000):
            pulled.append(n)
            yield b"x" * 1024

    transport.respond = lambda request: httpx.Response(200, content=chunks())
    monkeypatch.setattr(clients, "_resolve", _resolver("93.184.216.34"))
    with pytest.raises(ClientRefused):
        await load_client(URL)
    assert len(pulled) <= 66


async def test_connection_errors_refused(monkeypatch: pytest.MonkeyPatch, transport: Transport) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    transport.respond = fail
    monkeypatch.setattr(clients, "_resolve", _resolver("93.184.216.34"))
    with pytest.raises(ClientRefused):
        await load_client(URL)


async def test_resolution_failure_refused(monkeypatch: pytest.MonkeyPatch, transport: Transport) -> None:
    async def resolve(host: str) -> list[str]:
        raise OSError("no such host")

    monkeypatch.setattr(clients, "_resolve", resolve)
    with pytest.raises(ClientRefused):
        await load_client(URL)
    assert transport.requests == []


async def test_real_resolver_refuses_localhost(transport: Transport) -> None:
    # The unpatched resolver (localhost comes from the hosts file, not the network).
    assert all(not clients.is_public_address(a) for a in await clients._resolve("localhost"))  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(ClientRefused):
        await load_client("https://localhost/doc")
    assert transport.requests == []


ACCEPTED_REDIRECTS = [
    pytest.param("https://c.example/callback", id="https"),
    pytest.param("HTTPS://c.example/callback", id="https upper case"),
    pytest.param("http://localhost:3000/cb", id="http localhost"),
    pytest.param("http://127.0.0.1:3000/cb", id="http 127.0.0.1"),
    pytest.param("http://[::1]:3000/cb", id="http ipv6 loopback"),
    pytest.param("com.example.app:/callback", id="reverse-domain, no host"),
    pytest.param("cursor.example:/cb", id="dotted scheme"),
    pytest.param("com.example.app://callback", id="reverse-domain with host"),
    pytest.param("https://c.example:8443/callback", id="https with port"),
    pytest.param("https://93.184.216.34/cb", id="https ipv4"),
    pytest.param("https://[2606:4700::1]:8443/cb", id="https ipv6 with port"),
    pytest.param("http://localhost/cb", id="http localhost no port"),
    pytest.param("https://c.example/cb?x=%2F", id="percent in the path or query"),
]

REFUSED_REDIRECTS = [
    pytest.param("javascript://evil.example/%0Aalert(1);//", id="javascript"),
    pytest.param("JavaScript://evil.example/%0Aalert(1);//", id="javascript mixed case"),
    pytest.param("javascript:alert(1)", id="javascript no host"),
    pytest.param("data://evil.example/x", id="data"),
    pytest.param("data:text/html,<script>1</script>", id="data no host"),
    pytest.param("vbscript://evil.example/x", id="vbscript"),
    pytest.param("file://host/etc/passwd", id="file"),
    pytest.param("blob://evil.example/x", id="blob"),
    pytest.param("about://blank/x", id="about"),
    pytest.param("ftp://c.example/cb", id="ftp"),
    pytest.param("http://c.example/cb", id="http non-loopback"),
    pytest.param("http://localhost.evil.example/cb", id="http lookalike host"),
    pytest.param("https:///cb", id="https without host"),
    pytest.param("http:///cb", id="http without host"),
    pytest.param("myapp://callback", id="dotless custom scheme"),
    pytest.param("myapp:/callback", id="dotless custom scheme no host"),
    pytest.param("https://c.example/cb\r\nSet-Cookie: x=1", id="crlf"),
    pytest.param("https://c.example/cb\nx", id="lf"),
    pytest.param("https://c.example/cb\x00", id="nul"),
    pytest.param("https://c.example/cb\x7f", id="del"),
    pytest.param("https://c.example/c b", id="space"),
    pytest.param("https://c.example/cb\t", id="tab"),
    pytest.param("https://c.example/caf\u00e9", id="latin-1 non-ascii"),
    pytest.param("https://c.example/\u2603", id="non-latin-1"),
    pytest.param("https://\u0435xample.com/cb", id="non-ascii host"),
    pytest.param("https://evil.example\\@chatgpt.com/cb", id="backslash before userinfo"),
    pytest.param("http://evil.example\\@localhost/cb", id="backslash before userinfo loopback"),
    pytest.param("https://chatgpt.com@evil.example/cb", id="userinfo"),
    pytest.param("https://user:pass@c.example/cb", id="userinfo with password"),
    pytest.param("http://user@localhost/cb", id="userinfo loopback"),
    pytest.param("https://a%2eb.example/cb", id="percent in host"),
    pytest.param("http://127.0.0.1%2f@evil.example/cb", id="percent and userinfo loopback"),
    pytest.param("https:\\\\evil.example/cb", id="backslashes for slashes"),
    pytest.param("https://c.example/cb\\x", id="backslash in path"),
    pytest.param("com.example.app:\\cb", id="reverse-domain with backslash"),
    pytest.param("https://c.example:/cb", id="empty port"),
    pytest.param("https://c.example:99999/cb", id="port out of range"),
    pytest.param("https://c.example:80a/cb", id="port not digits"),
    pytest.param("https://[::1/cb", id="unclosed ipv6"),
    pytest.param("https://[not-ipv6]/cb", id="bracketed non-ipv6"),
]


@pytest.mark.parametrize("uri", ACCEPTED_REDIRECTS)
async def test_allowed_redirect_kinds_accepted(uri: str) -> None:
    set_fetch(Stub(body=json.dumps(_document(redirect_uris=[uri])).encode()))
    assert (await load_client(URL)).redirect_uris == (uri,)


@pytest.mark.parametrize("uri", REFUSED_REDIRECTS)
async def test_other_redirect_kinds_refused(uri: str) -> None:
    set_fetch(Stub(body=json.dumps(_document(redirect_uris=["https://c.example/ok", uri])).encode()))
    with pytest.raises(ClientRefused) as refused:
        await load_client(URL)
    assert refused.value.code == "invalid_client"
    assert "https" in str(refused.value)


# Slow DNS: lookups run on a small pool of their own, and fetches past its size are refused at once, so a client
# whose name never resolves cannot hold the event loop's default executor (password hashing, mail, storage).


class _BlockingLookup:
    """A stand-in for `getaddrinfo` that blocks until released, recording the thread it ran on."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.started = threading.Semaphore(0)
        self.threads: list[str] = []

    def __call__(self, host: str) -> list[str]:
        self.threads.append(threading.current_thread().name)
        self.started.release()
        self.release.wait(timeout=10)
        return ["93.184.216.34"]


@pytest.fixture
def blocking_lookup(monkeypatch: pytest.MonkeyPatch) -> Iterator[_BlockingLookup]:
    lookup = _BlockingLookup()
    monkeypatch.setattr(clients, "_lookup", lookup)
    yield lookup
    lookup.release.set()
    clients.close_lookups()


async def _saturate(lookup: _BlockingLookup) -> list[asyncio.Task[ClientDocument]]:
    tasks = [asyncio.create_task(load_client(f"{URL}/{n}")) for n in range(clients.FETCH_WORKERS)]
    for _ in tasks:
        assert await asyncio.to_thread(lookup.started.acquire, timeout=5)
    return tasks


async def _finish(lookup: _BlockingLookup, tasks: list[asyncio.Task[ClientDocument]]) -> None:
    lookup.release.set()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_saturated_fetches_refused_at_once(blocking_lookup: _BlockingLookup, transport: Transport) -> None:
    tasks = await _saturate(blocking_lookup)
    try:
        async with asyncio.timeout(1):
            with pytest.raises(ClientRefused) as refused:
                await load_client(URL)
        assert refused.value.code == "invalid_client"
    finally:
        await _finish(blocking_lookup, tasks)
    assert all(name.startswith("bast-oauth-lookup") for name in blocking_lookup.threads)


async def test_saturated_lookups_leave_the_default_executor_free(
    blocking_lookup: _BlockingLookup, transport: Transport
) -> None:
    tasks = await _saturate(blocking_lookup)
    try:
        async with asyncio.timeout(1):
            assert await asyncio.to_thread(lambda: 42) == 42
    finally:
        await _finish(blocking_lookup, tasks)


async def test_a_slot_frees_when_a_fetch_ends(blocking_lookup: _BlockingLookup, transport: Transport) -> None:
    await _finish(blocking_lookup, await _saturate(blocking_lookup))
    assert (await load_client(URL)).client_name == "Example client"


async def test_a_fetch_past_the_deadline_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole fetch, however slowly the bytes trickle: the per-read timeout alone would not end it."""

    class Trickle(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for _ in range(200):
                yield b" "
                await asyncio.sleep(0.05)

    monkeypatch.setattr(clients, "_lookup", lambda host: ["93.184.216.34"])  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(clients, "_transport", httpx.MockTransport(lambda request: httpx.Response(200, stream=Trickle())))
    monkeypatch.setattr(clients, "DEADLINE", 0.2)
    async with asyncio.timeout(3):
        with pytest.raises(ClientRefused, match="could not be fetched"):
            await load_client(URL)


async def test_the_fetch_ignores_the_environments_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    """A proxy would look the host up itself, past the address check."""
    asked: list[object] = []
    client_class = httpx.AsyncClient

    def recording(**options: Any) -> httpx.AsyncClient:
        asked.append(options.get("trust_env", True))
        return client_class(**options)

    monkeypatch.setattr(clients, "_lookup", lambda host: ["93.184.216.34"])  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(clients, "_transport", httpx.MockTransport(lambda request: httpx.Response(404)))
    monkeypatch.setattr(clients.httpx, "AsyncClient", recording)
    with pytest.raises(ClientRefused):
        await load_client(URL)
    assert asked == [False]


def test_site_local_addresses_are_not_public() -> None:
    assert not clients.is_public_address("fec0::1")
