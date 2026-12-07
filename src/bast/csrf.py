"""CSRF: refuse state-changing requests a browser marks as sent from another site.

Bast sets no cookies and reads credentials only from headers, but an app can add ambient trust a browser carries
for its user: a caller step that reads a cookie, an auth proxy whose cookie session becomes a header the app
trusts, or public actions on localhost or an intranet that rely on network position. The guard keeps a page on
another site from spending that trust. It is on by default. Settings:

- `CSRF_PROTECTION` (default true): false installs no guard.
- `CSRF_TRUSTED_ORIGINS` (default empty): extra origins whose pages may send state-changing requests without
  credentials. Same syntax as `CORS_ALLOWED_ORIGINS` (exact origins and `https://*.example.com` patterns, with
  the same refusals, shared-hosting domains included); a lone `*` is refused, pointing at `CSRF_PROTECTION=false`.
  Start-up raises `ConfigurationError` naming `CSRF_TRUSTED_ORIGINS` and the entry otherwise.

Each HTTP request is decided in this order:

1. Method GET, HEAD or OPTIONS: pass.
2. `Origin` or `Sec-Fetch-Site` sent more than once: refuse (fail closed on ambiguity).
3. A bearer token or an API key: an `Authorization` header whose scheme (before the first space) is `Bearer`,
   in any case, followed by a token, or an `X-API-Key` header with any value: pass. A browser never adds either
   by itself, and sends one cross-origin only after CORS approved a preflight; such a request never carries
   cookies, because Bast never sends `Access-Control-Allow-Credentials`, so it carries no trust the caller lacks.
   This keeps bearer and API-key callers (SPAs on other origins and `CORS_ALLOWED_ORIGINS=*` APIs included)
   working. HTTP authentication a browser does add by itself (`Basic`, `Digest`, `Negotiate`, `NTLM`) is not
   exempt. Nor is anything when the app has no caller step (`CsrfConfig.exempt_credentials` false): then
   nothing checks the credential, and with `CORS_ALLOWED_ORIGINS=*` any page could send a junk one.
4. `Origin` present and trusted: pass. Trusted is `APP_URL`'s origin (normalised as the MCP door normalises it),
   an origin an explicit or pattern entry of `CORS_ALLOWED_ORIGINS` matches (a lone `*` there extends no
   trust), or an origin an entry of `CSRF_TRUSTED_ORIGINS` matches. A request `Origin` is read as `bast.cors`
   reads it: `null`, anything but a bare http(s) origin, or one longer than `MAX_ORIGIN_BYTES` (not parsed) is
   never trusted.
5. `Sec-Fetch-Site` present: pass if `same-origin` or `none` (the user typed the URL or used a bookmark), refuse
   otherwise (`cross-site`, `same-site`, an unknown value, one longer than `MAX_SEC_FETCH_SITE_BYTES`).
6. No `Sec-Fetch-Site` but `Origin` present (`null` and unparsable values included): refuse.
7. Neither header (servers, CLIs, MCP clients, old browsers): pass.

A refusal is `403` with REST's error body (`forbidden`, "Cross-site request refused") and one INFO line on the
`bast` logger naming the method, the path and the `Origin` (each escaped and cut to `LOGGED_CHARS` characters,
between whole escapes);
no other header is logged. The guard never reads the body, and a refused request never reaches the app. A
non-HTTP scope passes through untouched. Which paths the guard covers is the installer's choice (`bast.app`):
the guard itself judges every HTTP request it is given.
"""

import logging
from dataclasses import dataclass
from typing import Final

from starlette.types import ASGIApp, Receive, Scope, Send

from bast.cors import CorsConfig, OriginRule, origin_rule, parse_origin, url_origin
from bast.doors import API_KEY_HEADER
from bast.errors import ConfigurationError
from bast.rest import error_body, json_response
from bast.settings import Settings

logger = logging.getLogger("bast")

REFUSED_MESSAGE: Final = "Cross-site request refused"

SAFE_METHODS: Final = frozenset({"GET", "HEAD", "OPTIONS"})

MAX_ORIGIN_BYTES: Final = 300
"""A longer `Origin` is never trusted, and not parsed: a real one (scheme, a host of at most 253 bytes, a port)
is at most about 270 bytes, and parsing costs Python time per byte of untrusted input."""

MAX_SEC_FETCH_SITE_BYTES: Final = 32
"""A longer `Sec-Fetch-Site` is an unknown value (refused), never stripped or lower-cased: real ones are at most
11 bytes (`same-origin`, `cross-site`)."""

LOGGED_CHARS: Final = 200
"""The refusal log line keeps at most this many characters of the path and of the `Origin`, each."""
TRUNCATED: Final = "…(truncated)"

_API_KEY: Final = API_KEY_HEADER.encode("latin-1")
_PASSING_SITES: Final = frozenset({b"same-origin", b"none"})


@dataclass(frozen=True)
class CsrfConfig:
    """The CSRF settings, checked and ready to serve."""

    app_origin: tuple[str, str, int] | None
    """`APP_URL`'s origin; `None` when it is not an http(s) URL with a host (then it trusts nothing)."""
    rules: tuple[OriginRule, ...]
    """`CORS_ALLOWED_ORIGINS`'s explicit and pattern rules, then `CSRF_TRUSTED_ORIGINS`'s."""
    exempt_credentials: bool = True
    """Whether a bearer token or an API key carries a request past the guard (step 3). The app sets it false when
    it has no caller step: then nothing checks the credential, so it proves nothing."""

    def trusts(self, origin: str) -> bool:
        """Whether a request `Origin` header value may send state-changing requests. One longer than
        `MAX_ORIGIN_BYTES` is not."""
        if len(origin) > MAX_ORIGIN_BYTES:
            return False
        parsed = parse_origin(origin)
        if parsed is None:
            return False
        return parsed == self.app_origin or any(rule.matches(parsed) for rule in self.rules)


def csrf_config(settings: Settings, cors: CorsConfig | None) -> CsrfConfig | None:
    """The CSRF config, or `None` (no guard) when `CSRF_PROTECTION` is false. `cors` is `cors_config(settings)`,
    built once by the caller (so its warnings are logged once); its explicit and pattern rules are trusted.

    Raises `ConfigurationError` naming `CSRF_TRUSTED_ORIGINS` for an entry that is not a valid origin rule, or a
    lone `*`.
    """
    if not settings.csrf_protection:
        return None
    trusted: list[OriginRule] = []
    for entry in settings.csrf_trusted_origins:
        if entry == "*":
            raise ConfigurationError(
                "CSRF_TRUSTED_ORIGINS entry '*' is not valid: trusting every origin turns the cross-site guard off; "
                "set CSRF_PROTECTION=false instead, or list the origins"
            )
        trusted.append(origin_rule(entry, "CSRF_TRUSTED_ORIGINS", star=False, risk="send state-changing requests"))
    cors_rules = () if cors is None else cors.rules  # a lone `*` (cors.any_origin) extends no trust
    return CsrfConfig(app_origin=url_origin(settings.app_url), rules=(*cors_rules, *trusted))


class CrossSiteGuard:
    """The ASGI layer that refuses cross-site state-changing requests (the rules: `bast.csrf`)."""

    def __init__(self, app: ASGIApp, *, config: CsrfConfig) -> None:
        self.app = app
        self.config = config

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in SAFE_METHODS or self._allowed(scope):
            await self.app(scope, receive, send)
            return
        # Cut each raw value to one character past the cap before joining or decoding it: a huge one costs nothing.
        head = LOGGED_CHARS + 1
        origin = b", ".join(value[:head] for value in _values(scope, b"origin"))[:head].decode("latin-1") or "-"
        logger.info(
            "Cross-site request refused: %s %s (Origin: %s)",
            scope["method"],
            _loggable(scope["path"][:head]),
            _loggable(origin),
        )
        await json_response(error_body("forbidden", REFUSED_MESSAGE), 403)(scope, receive, send)

    def _allowed(self, scope: Scope) -> bool:
        return cross_site_allowed(scope, self.config)


def cross_site_allowed(scope: Scope, config: CsrfConfig) -> bool:
    """Steps 2 to 7 of the decision, for a request with an unsafe method, from one pass over the raw headers. The
    page door (`bast.views`) asks it too, with `exempt_credentials` false: a page never reads a bearer token."""
    origins: list[bytes] = []
    sites: list[bytes] = []
    credential = False
    check_credentials = config.exempt_credentials
    for name, value in scope["headers"]:
        if not name.islower():  # ASGI servers send lower-case names; lower only the odd one out
            name = name.lower()
        if name == b"origin":
            origins.append(value)
        elif name == b"sec-fetch-site":
            sites.append(value)
        elif check_credentials and not credential:
            credential = _is_credential(name, value)
    if len(origins) > 1 or len(sites) > 1:
        return False
    if credential:
        return True
    if origins and len(origins[0]) <= MAX_ORIGIN_BYTES and config.trusts(origins[0].decode("latin-1")):
        return True
    if sites:
        site = sites[0]
        return len(site) <= MAX_SEC_FETCH_SITE_BYTES and site.strip().lower() in _PASSING_SITES
    return not origins


def _is_credential(name: bytes, value: bytes) -> bool:
    """Whether the header `name` (lower-case) is a credential a page must know to send: `X-API-Key` (any value),
    or `Authorization` with the `Bearer` scheme (any case) and a token. Not HTTP authentication a browser adds by
    itself (Basic, Digest, Negotiate, NTLM)."""
    if name == _API_KEY:
        return True
    if name != b"authorization":
        return False
    scheme, _, token = value.strip().partition(b" ")
    return scheme.lower() == b"bearer" and token.strip() != b""


def _values(scope: Scope, name: bytes) -> list[bytes]:
    """Every value of the header `name` (lower-case) in the raw ASGI headers, duplicates kept."""
    return [value for key, value in scope["headers"] if key.lower() == name]


def _loggable(text: str) -> str:
    """`text` with backslashes, control and non-ASCII characters escaped, so a value cannot forge a log line, and
    at most `LOGGED_CHARS` characters long once escaped (then marked `TRUNCATED`), so a huge value cannot flood the
    log. It is cut between whole escapes, never inside one."""
    head = text[:LOGGED_CHARS]
    marker = TRUNCATED if len(text) > LOGGED_CHARS else ""
    if head.isascii() and head.isprintable() and "\\" not in head:
        return head + marker  # nothing to escape: the common case, long or not
    kept: list[str] = []
    size = 0
    for char in head:
        escaped = char.encode("unicode_escape").decode("ascii")
        size += len(escaped)
        if size > LOGGED_CHARS:
            return "".join(kept) + TRUNCATED
        kept.append(escaped)
    return "".join(kept) + marker
