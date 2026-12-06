"""CORS: which browser origins may read this app's responses.

CORS is closed by default: with `CORS_ALLOWED_ORIGINS` empty no CORS header is ever sent. Settings:

- `CORS_ALLOWED_ORIGINS`: comma-separated origins (or a JSON list) allowed to read responses.
- `CORS_ALLOWED_METHODS` (default `GET, POST, PUT, PATCH, DELETE`): methods a preflight may ask for, upper-cased.
- `CORS_ALLOWED_HEADERS` (default `Authorization, Content-Type`): request headers a preflight may ask for. The
  organization header (`ORGANIZATION_HEADER`) is always allowed, even when this setting is overridden.
- `CORS_EXPOSED_HEADERS` (default `Retry-After`): response headers a page may read; `*` alone exposes every one.
- `CORS_MAX_AGE` (default `600`, at least 0): seconds a browser caches a preflight answer.

Each method and header name must be an RFC 9110 token (ASCII letters, digits and ``!#$%&'*+-.^_`|~``); `*` is
refused in `CORS_ALLOWED_METHODS` and `CORS_ALLOWED_HEADERS`. Start-up raises `ConfigurationError` naming the
setting and the entry otherwise.

An entry of `CORS_ALLOWED_ORIGINS` is one of:

- An exact origin, `scheme://host[:port]`. Scheme and host are compared in lower case and the default port (80 for
  http, 443 for https) may be left out or given.
- A pattern, `https://*.myapp.pages.dev`. `*` is only ever the whole leftmost host label and matches exactly one
  label: `pr-123.myapp.pages.dev` matches; `a.b.myapp.pages.dev` and `myapp.pages.dev` do not. Scheme and port must
  match as for an exact origin. The part after `*.` needs at least two labels (`https://*.com` is refused) and may
  not be a shared-hosting domain anyone can host under (`SHARED_HOSTING_BASES`: `github.io`, `pages.dev`,
  `co.uk`, ...).
- `*` alone: any http(s) origin. Start-up logs a warning that every origin is allowed. Other entries listed with it
  are redundant.

Start-up refuses (`ConfigurationError` naming the entry) an entry with no scheme, a scheme other than http or https,
a path (a trailing `/` included), a query, a fragment, user information, an empty port (a trailing `:`), a `*`
anywhere but the whole leftmost label, and an entry that could never match a browser's `Origin`: a non-ASCII host
(give its punycode form, `xn--...`), a host with a trailing dot or a backslash, or port 0.

A request `Origin` that is `null`, or is not an http(s) origin in this exact form, never matches, not even `*`.
"""

import logging
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from bast.errors import ConfigurationError
from bast.rest import error_body, json_response
from bast.settings import Settings


logger = logging.getLogger("bast")

_DEFAULT_PORTS = {"http": 80, "https": 443}


def _split(value: str) -> tuple[str, str, int] | None:
    """`(scheme, host, port)` of a bare http(s) origin, lower-cased with the default port filled in, else `None`."""
    if "?" in value or "#" in value or value.endswith(":") or any(c.isspace() for c in value):
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
        host = parts.hostname
    except ValueError:
        return None
    scheme = parts.scheme
    if scheme not in _DEFAULT_PORTS or not host or parts.path or parts.username is not None or parts.password is not None:
        return None
    return scheme, host, _DEFAULT_PORTS[scheme] if port is None else port


def parse_origin(value: str) -> tuple[str, str, int] | None:
    """A request `Origin` as `(scheme, host, port)`, lower-cased with the default port filled in.

    `None` for `null`, a non-http(s) scheme, a missing host, or anything beyond `scheme://host[:port]`.
    """
    parsed = _split(value)
    return None if parsed is None or "*" in parsed[1] else parsed


def url_origin(url: str) -> tuple[str, str, int] | None:
    """The origin of `url` (scheme, host, port; case and default port normalised), or `None` when it has none
    (not an http(s) URL with a host, or the `null` origin). Lenient: a path, query or surrounding whitespace is
    ignored, so it suits a configured URL such as `APP_URL`; a request `Origin` is read with `parse_origin`."""
    try:
        parts = urlsplit(url.strip())
        scheme, host, port = parts.scheme.lower(), parts.hostname, parts.port
    except ValueError:
        return None
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    return scheme, host.lower(), port if port is not None else _DEFAULT_PORTS[scheme]


@dataclass(frozen=True)
class OriginRule:
    """One allowed origin: exact, or (`wildcard`) any single label in front of `host`."""

    scheme: str
    host: str
    """Without the `*.` of a pattern."""
    port: int
    wildcard: bool

    def matches(self, origin: tuple[str, str, int]) -> bool:
        scheme, host, port = origin
        if scheme != self.scheme or port != self.port:
            return False
        if not self.wildcard:
            return host == self.host
        label, dot, rest = host.partition(".")
        return bool(label) and dot == "." and rest == self.host


SHARED_HOSTING_BASES: Final = frozenset(
    {
        "github.io", "gitlab.io", "pages.dev", "workers.dev", "vercel.app", "netlify.app", "herokuapp.com",
        "azurewebsites.net", "azurestaticapps.net", "cloudfront.net", "web.app", "firebaseapp.com", "appspot.com",
        "onrender.com", "fly.dev", "railway.app", "glitch.me", "ngrok.io", "ngrok-free.app", "trycloudflare.com",
        "blogspot.com", "co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "co.nz", "co.jp",
        "com.br", "com.cn", "co.in", "co.za",
    }
)
"""Domains anyone can host a site under: `https://*.<one of these>` is refused. A guard, not a public-suffix list."""


def _never_matches(host: str, port: int) -> str | None:
    """Why an entry that parses can never equal a browser's `Origin`, else `None`."""
    if not host.isascii():
        return "a browser sends a non-ASCII host in its punycode form: use that (e.g. https://xn--bcher-kva.example)"
    if host.endswith("."):
        return "a host with a trailing dot never matches: drop the trailing dot"
    if "\\" in host:
        return "a host may not contain a backslash"
    if port == 0:
        return "port 0 is not a port a browser sends"
    return None


def origin_rule(entry: str, setting: str, *, star: bool = True, risk: str = "read responses") -> OriginRule:
    """The rule an origin entry of `setting` (`CORS_ALLOWED_ORIGINS`'s syntax) stands for. A lone `*` is the
    caller's to handle before; `star` says whether the setting accepts one, so the error does not suggest it.
    `risk`: what a stranger's page could do were a shared-hosting pattern allowed, for that error.

    Raises `ConfigurationError` naming `setting` and the entry for an entry that is not a valid origin rule.
    """
    parsed = _split(entry) if "://" in entry else None
    if parsed is not None:
        scheme, host, port = parsed
        reason = _never_matches(host, port)
        if reason is not None:
            raise ConfigurationError(f"{setting} entry {entry!r} is not valid: {reason}")
        if "*" not in host:
            return OriginRule(scheme, host, port, False)
        base = host[2:]
        if host.startswith("*.") and "*" not in base and len(base.split(".")) >= 2 and all(base.split(".")):
            if base in SHARED_HOSTING_BASES:
                raise ConfigurationError(
                    f"{setting} entry {entry!r} is not valid: {base} is a shared domain anyone can host "
                    f"under, so the pattern would let strangers' pages {risk}; list your own origins instead"
                )
            return OriginRule(scheme, base, port, True)
    raise ConfigurationError(
        f"{setting} entry {entry!r} is not valid: use {"'*', " if star else ""}an origin such as "
        "https://app.example.com, "
        "or https://*.example.com (http or https only; no path, query or user information; '*' only as the whole leftmost host label "
        "with at least two labels after it)"
    )


def _join(items: list[str]) -> str:
    return ", ".join(items)


_TOKEN_CHARS: Final = frozenset("!#$%&'*+-.^_`|~0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")
"""RFC 9110 `tchar`: what a method or header name may be made of."""


def _tokens(setting: str, entries: list[str], *, star: bool) -> list[str]:
    """`entries`, each checked to be an RFC 9110 token; `*` alone is refused unless `star`."""
    for entry in entries:
        if entry == "*":
            if not star:
                raise ConfigurationError(
                    f"{setting} entry {entry!r} is not valid: '*' is not allowed here; list each name"
                )
        elif not entry or not set(entry) <= _TOKEN_CHARS:
            raise ConfigurationError(
                f"{setting} entry {entry!r} is not valid: a name may only hold ASCII letters, digits and "
                "!#$%&'*+-.^_`|~"
            )
    return entries


@dataclass(frozen=True)
class CorsConfig:
    """The CORS settings, checked and ready to serve."""

    rules: tuple[OriginRule, ...]
    any_origin: bool
    methods: frozenset[str]
    """Upper-case."""
    headers: frozenset[str]
    """Lower-case, the organization header included."""
    allow_methods: str
    allow_headers: str
    expose_headers: str
    """Empty when there are none."""
    max_age: str

    def allows(self, origin: str) -> bool:
        """Whether a request `Origin` header value may read responses."""
        parsed = parse_origin(origin)
        if parsed is None:
            return False
        return self.any_origin or any(rule.matches(parsed) for rule in self.rules)


def cors_config(settings: Settings) -> CorsConfig | None:
    """The CORS config, or `None` (CORS off) when `CORS_ALLOWED_ORIGINS` is empty.

    Raises `ConfigurationError` for an entry that is not a valid origin rule.
    """
    entries = settings.cors_allowed_origins
    if not entries:
        return None
    any_origin = "*" in entries
    rules = tuple(origin_rule(entry, "CORS_ALLOWED_ORIGINS") for entry in entries if entry != "*")
    if any_origin:
        logger.warning("CORS_ALLOWED_ORIGINS contains '*': every origin may read this app's responses")
    methods = [method.upper() for method in _tokens("CORS_ALLOWED_METHODS", settings.cors_allowed_methods, star=False)]
    headers = list(_tokens("CORS_ALLOWED_HEADERS", settings.cors_allowed_headers, star=False))
    exposed = _tokens("CORS_EXPOSED_HEADERS", settings.cors_exposed_headers, star=True)
    if settings.organization_header.lower() not in {header.lower() for header in headers}:
        headers.append(settings.organization_header)
    return CorsConfig(
        rules=rules,
        any_origin=any_origin,
        methods=frozenset(methods),
        headers=frozenset(header.lower() for header in headers),
        allow_methods=_join(methods),
        allow_headers=_join(headers),
        expose_headers=_join(exposed),
        max_age=str(settings.cors_max_age),
    )


SKIPPED_PATHS: Final = ("/mcp",)
"""Paths the layer never touches (each, and everything under it): the MCP door checks `Origin` itself."""

_PREFLIGHT_VARY: Final = "Origin, Access-Control-Request-Method, Access-Control-Request-Headers"


def _skipped(scope: Scope) -> bool:
    """Whether the request is for a skipped path, judged on the route path (the path below any `root_path`)."""
    path: str = scope["path"]
    root_path: str = scope.get("root_path", "")
    if root_path and (path == root_path or path.startswith(f"{root_path}/")):
        path = path[len(root_path) :]
    return any(path == skipped or path.startswith(f"{skipped}/") for skipped in SKIPPED_PATHS)


class CorsLayer:
    """The ASGI layer in front of the whole app when CORS is on.

    Passed through untouched: a non-HTTP scope and a skipped path (`SKIPPED_PATHS`, matched below any
    `root_path`). Every other response, whatever the status and whether or not the request sent `Origin`, gets
    `Origin` merged into `Vary` (left alone when `Vary` is `*`), so a shared cache never hands one origin's
    answer to another. A preflight (`OPTIONS` with `Origin` and `Access-Control-Request-Method`) is answered
    here and never reaches the app: `204` with the `Access-Control-Allow-*` headers when the origin, the method
    and every requested header are allowed, else `403` (`forbidden`). Any other request is served by the app,
    and a response to an allowed origin also gets `Access-Control-Allow-Origin` (the origin as sent) and
    `Access-Control-Expose-Headers` (when there are any).
    Errors the app raises are not caught: they reach the server as before.
    """

    def __init__(self, app: ASGIApp, config: CorsConfig) -> None:
        self.app = app
        self.config = config

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or _skipped(scope):
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        requested_method = headers.get("access-control-request-method")
        if origin is not None and scope["method"] == "OPTIONS" and requested_method is not None:
            await self._preflight(origin, requested_method, headers.get("access-control-request-headers", ""))(
                scope, receive, send
            )
            return
        allowed = origin is not None and self.config.allows(origin)

        async def send_with_cors(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])  # optional in ASGI; MutableHeaders needs the key
                response_headers = MutableHeaders(scope=message)
                _vary_on_origin(response_headers)
                if allowed and origin is not None:
                    response_headers["Access-Control-Allow-Origin"] = origin
                    if self.config.expose_headers:
                        response_headers["Access-Control-Expose-Headers"] = self.config.expose_headers
            await send(message)

        await self.app(scope, receive, send_with_cors)

    def _preflight(self, origin: str, method: str, requested_headers: str) -> ASGIApp:
        config = self.config
        wanted = {header.strip().lower() for header in requested_headers.split(",")} - {""}
        if config.allows(origin) and method.upper() in config.methods and wanted <= config.headers:
            return Response(
                status_code=204,
                headers={
                    "Access-Control-Allow-Origin": origin,
                    "Access-Control-Allow-Methods": config.allow_methods,
                    "Access-Control-Allow-Headers": config.allow_headers,
                    "Access-Control-Max-Age": config.max_age,
                    "Vary": _PREFLIGHT_VARY,
                },
            )
        return json_response(error_body("forbidden", "CORS preflight not allowed"), 403, {"Vary": _PREFLIGHT_VARY})


def _vary_on_origin(headers: MutableHeaders) -> None:
    """Add `Origin` to the response's `Vary`, keeping what is there and never twice (in any case). A `Vary: *`
    already covers every request header and is left as it is."""
    present = [item.strip() for value in headers.getlist("vary") for item in value.split(",") if item.strip()]
    if any(item.lower() in ("origin", "*") for item in present):
        return
    headers["Vary"] = ", ".join([*present, "Origin"])
