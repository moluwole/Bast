"""Client ID Metadata Documents: an MCP client's `client_id` is an https URL, and the JSON document there
says who the client is (its name) and where codes may be sent (its redirect URIs).

The authorization server fetches a URL the client chooses, so the fetch is guarded against reaching inside
the network: the host must be a name (not an IP literal), every address it resolves to must be public, and
the connection goes to the vetted address itself (no second lookup an attacker could answer differently),
with TLS still checking the certificate against the name. Redirects are not followed, the body is capped,
and the whole fetch has a deadline.

Fetches are few at a time: name lookups run on a small thread pool of their own (`FETCH_WORKERS` threads), and
a fetch that would make more than `FETCH_WORKERS` at once is refused at once (`invalid_client`), not queued.
A name that never resolves holds a lookup thread past the deadline (the deadline ends the wait, not the
thread), so it must not hold the event loop's default executor, which password hashing, mail and storage use.
"""

import asyncio
import ipaddress
import json
import re
import socket
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, cast
from urllib.parse import urlsplit, urlunsplit

import httpx

__all__ = ["ClientDocument", "ClientRefused", "Fetch", "load_client", "set_fetch"]

MAX_CLIENT_ID: Final = 2048
MAX_DOCUMENT: Final = 64 * 1024
MAX_NAME: Final = 200
CACHE_SIZE: Final = 256
DEFAULT_CACHE_SECONDS: Final = 300
MAX_CACHE_SECONDS: Final = 3600
TIMEOUT: Final = 5
"""Seconds, for each of connect, read and write."""
DEADLINE: Final = 10
"""Seconds for the whole fetch, lookup included, so a server trickling bytes cannot hold it open."""
FETCH_WORKERS: Final = 4
"""Client documents fetched at once, and threads for their name lookups; a fetch past this is refused."""

type Fetch = Callable[[str], Awaitable[tuple[int, Mapping[str, str], bytes]]]
"""Fetch a URL: (status, headers, body). The body may be cut just past `MAX_DOCUMENT`."""


@dataclass(frozen=True)
class ClientDocument:
    client_id: str
    client_name: str
    redirect_uris: tuple[str, ...]

    def lists(self, redirect_uri: str) -> bool:
        """Whether the document lists `redirect_uri`: exactly, character for character, or, for `http` to a loopback
        host, with any port (RFC 8252 section 7.3: an app on the person's machine listens on the port it was given)."""
        if redirect_uri in self.redirect_uris:
            return True
        sent = _without_port(redirect_uri)
        return sent is not None and any(_without_port(listed) == sent for listed in self.redirect_uris)


class ClientRefused(Exception):
    """The `client_id` or its document is not acceptable. `code` is the OAuth error code."""

    code: str

    def __init__(self, message: str, code: str = "invalid_client") -> None:
        super().__init__(message)
        self.code = code


# Test seams: `_transport` replaces the network under the real fetch; `_now` is the clock for the cache.
_transport: httpx.AsyncBaseTransport | None = None
_cache: dict[str, tuple[float, ClientDocument]] = {}
_MAX_AGE: Final = re.compile(r"(?:^|,)\s*max-age\s*=\s*\"?(\d+)\"?\s*(?:,|$)", re.IGNORECASE)
_NO_STORE: Final = re.compile(r"(?:^|,)\s*no-(?:store|cache)\s*(?:[,=]|$)", re.IGNORECASE)
_PERCENT_DOT: Final = re.compile(r"%2e", re.IGNORECASE)
_NAT64: Final = ipaddress.IPv6Network("64:ff9b::/96")
_IPV4_COMPATIBLE: Final = ipaddress.IPv6Network("::/96")


def _now() -> float:
    return time.monotonic()


def clear_cache() -> None:
    """Forget every cached document."""
    _cache.clear()


def cache_seconds(headers: Mapping[str, str]) -> int:
    """How long a document may be cached: `Cache-Control: max-age`, at most an hour; 0 for no-store or
    no-cache; five minutes when the header says nothing about it."""
    value = next((v for k, v in headers.items() if k.lower() == "cache-control"), None)
    if value is None:
        return DEFAULT_CACHE_SECONDS
    if _NO_STORE.search(value):
        return 0
    match = _MAX_AGE.search(value)
    if match is None:
        return DEFAULT_CACHE_SECONDS
    digits = match.group(1)
    # A huge value is clamped before `int()`, which refuses strings past 4300 digits.
    return MAX_CACHE_SECONDS if len(digits) > 9 else min(int(digits), MAX_CACHE_SECONDS)


def is_public_address(address: str) -> bool:
    """Whether `address` is a public unicast address. Anything that is not plainly so is refused: private,
    loopback, link-local, multicast, reserved and unspecified addresses, and IPv6 forms that carry an IPv4
    address (mapped, compatible, NAT64, 6to4, Teredo) unless the IPv4 address inside is public."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_public_address(str(ip.ipv4_mapped))
        if ip.is_site_local or ip.teredo is not None or ip.sixtofour is not None or ip in _IPV4_COMPATIBLE:
            return False
        if ip in _NAT64:
            return is_public_address(str(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)))
    return ip.is_global and not (
        ip.is_multicast or ip.is_reserved or ip.is_unspecified or ip.is_loopback or ip.is_link_local or ip.is_private
    )


_lookup_pool: ThreadPoolExecutor | None = None
_fetch_slots: asyncio.Semaphore | None = None


def _lookup(host: str) -> list[str]:
    """Every address `host` resolves to (blocking; runs on the lookup pool)."""
    return [str(info[4][0]) for info in socket.getaddrinfo(host, None, type=0, proto=0)]


def _lookups() -> ThreadPoolExecutor:
    global _lookup_pool
    if _lookup_pool is None:
        _lookup_pool = ThreadPoolExecutor(max_workers=FETCH_WORKERS, thread_name_prefix="bast-oauth-lookup")
    return _lookup_pool


def _slots() -> asyncio.Semaphore:
    # Never waited on (a full one refuses), so it binds to no event loop and one serves them all.
    global _fetch_slots
    if _fetch_slots is None:
        _fetch_slots = asyncio.Semaphore(FETCH_WORKERS)
    return _fetch_slots


def close_lookups() -> None:
    """Stop the lookup pool's threads (it starts again when next needed)."""
    global _lookup_pool
    pool, _lookup_pool = _lookup_pool, None
    if pool is not None:
        pool.shutdown(wait=True, cancel_futures=True)


async def _resolve(host: str) -> list[str]:
    """Every address `host` resolves to, looked up on the lookup pool."""
    return await asyncio.get_running_loop().run_in_executor(_lookups(), _lookup, host)


async def _real_fetch(url: str) -> tuple[int, Mapping[str, str], bytes]:
    parts = urlsplit(url)
    host = parts.hostname
    assert host is not None  # `_check_client_id` saw to it
    # One message for both, so a caller cannot tell which internal names exist (split-horizon DNS).
    unreachable = "The client_id's host does not resolve to public addresses only."
    try:
        addresses = await _resolve(host)
    except (OSError, UnicodeError) as exc:
        raise ClientRefused(unreachable) from exc
    if not addresses or not all(is_public_address(a) for a in addresses):
        raise ClientRefused(unreachable)
    address = addresses[0].split("%", 1)[0]
    netloc = f"[{address}]" if ":" in address else address
    host_header = host
    if parts.port is not None:
        netloc += f":{parts.port}"
        host_header += f":{parts.port}"
    pinned = urlunsplit(("https", netloc, parts.path, parts.query, ""))
    headers = {"Host": host_header, "Accept": "application/json", "Accept-Encoding": "identity"}
    async with httpx.AsyncClient(
        follow_redirects=False, timeout=TIMEOUT, trust_env=False, transport=_transport
    ) as client:
        async with client.stream("GET", pinned, headers=headers, extensions={"sni_hostname": host}) as response:
            if response.status_code != 200:
                return response.status_code, dict(response.headers), b""
            if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
                raise ClientRefused("The client's metadata document is content-encoded.")
            body = bytearray()
            async for chunk in response.aiter_bytes():  # identity only (checked above), so not decoded
                body += chunk
                if len(body) > MAX_DOCUMENT:
                    break
            return response.status_code, dict(response.headers), bytes(body[: MAX_DOCUMENT + 1])


async def _guarded_fetch(url: str) -> tuple[int, Mapping[str, str], bytes]:
    slots = _slots()
    if slots.locked():
        raise ClientRefused("Too many sign-ins are being checked at once; try again shortly.")
    try:
        async with slots, asyncio.timeout(DEADLINE):
            return await _real_fetch(url)
    except ClientRefused:
        raise
    except (httpx.HTTPError, OSError, TimeoutError) as exc:
        # One message for every network failure, so refusals do not map the network for the caller.
        raise ClientRefused("The client's metadata document could not be fetched.") from exc


_fetch: Fetch = _guarded_fetch


def set_fetch(fetch: Fetch | None) -> None:
    """Replace how documents are fetched (a test seam); `None` restores the real fetch."""
    global _fetch
    _fetch = fetch if fetch is not None else _guarded_fetch


def _check_client_id(client_id: str) -> None:
    if not client_id or len(client_id) > MAX_CLIENT_ID:
        raise ClientRefused("The client_id must be a URL of at most 2048 characters.")
    if any(c <= " " or c in "\x7f\\" for c in client_id) or not client_id.isascii():
        raise ClientRefused("The client_id must not contain spaces, backslashes, control or non-ASCII characters.")
    try:
        parts = urlsplit(client_id)
        host = parts.hostname
        _ = parts.port  # raises ValueError for a bad port
    except ValueError as exc:
        raise ClientRefused("The client_id is not a valid URL.") from exc
    if parts.scheme != "https" or not client_id.startswith("https://"):
        raise ClientRefused("The client_id must be an https URL.")
    if not host:
        raise ClientRefused("The client_id must have a host.")
    if "@" in parts.netloc:
        raise ClientRefused("The client_id must not carry a user name or password.")
    if "#" in client_id:
        raise ClientRefused("The client_id must not have a fragment.")
    if parts.path in ("", "/"):
        raise ClientRefused("The client_id must have a path.")
    # A `.` or `..` segment (or its %2e form) would be normalised away before the fetch, so the document
    # fetched would not be the one the client_id names.
    if any(_PERCENT_DOT.sub(".", segment) in (".", "..") for segment in parts.path.split("/")):
        raise ClientRefused("The client_id's path must not contain . or .. segments.")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ClientRefused("The client_id's host must be a name, not an IP address.")


_LOOPBACK_HOSTS: Final = frozenset({"localhost", "127.0.0.1", "::1"})
_UNSAFE_URI: Final = re.compile(r"[\x00-\x20\x7f\\]|[^\x00-\x7f]")  # control, space, backslash, non-ASCII
_LABEL: Final = r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?"
_HOST_NAME: Final = re.compile(rf"{_LABEL}(?:\.{_LABEL})*\.?")
"""A DNS name (an IPv4 address is one too, by its shape); `_` allowed, as browsers allow it."""
_ENDS_IN_A_NUMBER: Final = re.compile(r"(?:.*\.)?(?:[0-9]+|0[xX][0-9A-Fa-f]*)\.?")
"""A host browsers read as an IPv4 address, or refuse (the WHATWG URL standard, "ends in a number")."""
_UNSHOWABLE: Final = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")
"""Control characters, line breaks, text-direction marks and lone surrogates: a name holding one is not shown as written."""
_AUTHORITY: Final = re.compile(r"(?P<host>\[[0-9A-Fa-f:.]+\]|[^\[\]:]+)(?::(?P<port>[0-9]{1,5}))?")


_BLANK: Final = frozenset("\u115f\u1160\u3164\uffa0\u2800")
"""The Hangul fillers (letters) and the empty Braille cell (a symbol)."""


def _visible(character: str) -> bool:
    """A letter, digit, mark of punctuation or symbol, except those drawn as a blank."""
    return unicodedata.category(character)[0] in "LNPS" and character not in _BLANK


def _plain_authority(netloc: str) -> bool:
    """Whether `netloc` is exactly a host name, an IPv4 address or a bracketed IPv6 address, with an optional
    port: no user name or password, no percent-encoding, nothing a browser could read as another host. An address
    must be in its canonical form: a browser goes to 127.0.0.1 for `2130706433`, `127.1` and `0x7f.1`, which the
    consent page would show as they are written."""
    match = _AUTHORITY.fullmatch(netloc)
    if match is None:
        return False
    port = match.group("port")
    if port is not None and not 0 < int(port) <= 65535:
        return False
    host = match.group("host")
    if host.startswith("["):
        try:
            address = ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            return False
        # An IPv4 address inside has two spellings, which Python versions and browsers choose between differently.
        return address.ipv4_mapped is None and str(address) == host[1:-1]
    if _ENDS_IN_A_NUMBER.fullmatch(host):
        try:
            return str(ipaddress.IPv4Address(host)) == host
        except ValueError:
            return False
    return len(host) <= 253 and _HOST_NAME.fullmatch(host) is not None


_LOOPBACK_REDIRECT: Final = re.compile(r"(http://(?:localhost|127\.0\.0\.1|\[::1\]))(?::[0-9]{1,5})?([/?].*)?")


def _without_port(value: str) -> tuple[str, str] | None:
    """An `http` loopback redirect URI as (scheme and host, everything after the port); None for any other URI."""
    match = _LOOPBACK_REDIRECT.fullmatch(value) if _allowed_redirect(value) else None
    return None if match is None else (match[1], match[2] or "")


def _allowed_redirect(value: str) -> bool:
    """Whether a client document may list `value` as a redirect URI. Only the kinds OAuth 2.1 and RFC 8252
    allow a native or web client to use: `https` with a host; `http` to a loopback host (RFC 8252 section 7.3);
    or a private-use scheme containing a dot, i.e. a reverse-domain name (RFC 8252 section 7.1), with or
    without a host. Everything else (`javascript:`, `data:`, `file:`, plain `http`, dotless custom schemes...)
    is refused, because the browser is sent to the URI and a script scheme would run in the app's origin.
    Schemes compare case-insensitively; control, whitespace and non-ASCII characters are refused outright
    (they would reach a `Location` header).

    The host shown on the consent page must be the host the browser goes to. Python and browsers disagree on
    some URLs (a browser reads `https://evil.example\\@chatgpt.com/` as host `evil.example`; Python as
    `chatgpt.com`), so a backslash is refused anywhere, and for `https` and `http` the authority must be
    exactly a host name, IPv4 or `[IPv6]` address with an optional port: no user name or password, no `%`."""
    if not value or _UNSAFE_URI.search(value):
        return False
    try:
        parts = urlsplit(value)
        host = parts.hostname
        _ = parts.port  # raises ValueError for a bad port
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    if scheme in ("https", "http"):
        if not value[len(scheme) :].startswith("://") or not _plain_authority(parts.netloc):
            return False
        return bool(host) if scheme == "https" else host in _LOOPBACK_HOSTS
    return "." in scheme


def _signs_in_without_secret(doc: Mapping[str, Any]) -> bool:
    """Whether the client may use `none` at the token endpoint, the one method Bast has. The list
    `token_endpoint_auth_methods_supported` decides when there is one (ChatGPT prefers a signed assertion and lists
    `none` beside it); else `token_endpoint_auth_method`; with neither it is `none`
    (draft-ietf-oauth-client-id-metadata-document-03 section 5)."""
    if "token_endpoint_auth_methods_supported" in doc:
        methods = doc["token_endpoint_auth_methods_supported"]
        return isinstance(methods, list) and "none" in cast(list[object], methods)
    return doc.get("token_endpoint_auth_method", "none") == "none"


def _parse(client_id: str, body: bytes) -> ClientDocument:
    if len(body) > MAX_DOCUMENT:
        raise ClientRefused("The client's metadata document is larger than 64 KiB.")
    try:
        data: Any = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:  # RecursionError: nesting too deep
        raise ClientRefused("The client's metadata document is not JSON.") from exc
    if not isinstance(data, dict):
        raise ClientRefused("The client's metadata document is not a JSON object.")
    doc: dict[str, Any] = data  # pyright: ignore[reportUnknownVariableType]
    if doc.get("client_id") != client_id:
        raise ClientRefused("The client's metadata document names a different client_id.")
    name = doc.get("client_name")
    if not isinstance(name, str) or not any(_visible(character) for character in name):
        raise ClientRefused("The client's metadata document has no client_name.")
    if _UNSHOWABLE.search(name):
        raise ClientRefused("The client's metadata document has a client_name with control or text-direction characters.")
    uris = doc.get("redirect_uris")
    items: list[object] = cast(list[object], uris) if isinstance(uris, list) else []
    redirect_uris = tuple(u for u in items if isinstance(u, str) and _allowed_redirect(u))
    if not items or len(redirect_uris) != len(items):
        raise ClientRefused("The client's metadata document needs redirect_uris, a list of https URLs, http loopback URLs or reverse-domain app URLs.")
    if not _signs_in_without_secret(doc):
        raise ClientRefused("The client's metadata document must allow none as a token endpoint authentication method.")
    return ClientDocument(client_id=client_id, client_name=name[:MAX_NAME], redirect_uris=redirect_uris)


def _remember(client_id: str, doc: ClientDocument, seconds: int) -> None:
    _cache.pop(client_id, None)
    if seconds <= 0:
        return
    while len(_cache) >= CACHE_SIZE:
        del _cache[next(iter(_cache))]
    _cache[client_id] = (_now() + seconds, doc)


async def load_client(client_id: str) -> ClientDocument:
    """The client whose `client_id` is this URL, from its metadata document (cached). Raises `ClientRefused`
    when the URL or the document is not acceptable, or the document cannot be fetched."""
    _check_client_id(client_id)
    cached = _cache.get(client_id)
    if cached is not None:
        expires, doc = cached
        if _now() < expires:
            return doc
        del _cache[client_id]
    status, headers, body = await _fetch(client_id)
    if status != 200:
        raise ClientRefused(f"The client's metadata document answered {status}, not 200.")
    doc = _parse(client_id, body)
    _remember(client_id, doc, cache_seconds(headers))
    return doc
