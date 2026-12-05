"""CORS: which browser origins may read this app's responses.

CORS is closed by default: with `CORS_ALLOWED_ORIGINS` empty no CORS header is ever sent. Settings:

- `CORS_ALLOWED_ORIGINS`: comma-separated origins (or a JSON list) allowed to read responses.
- `CORS_ALLOWED_METHODS` (default `GET, POST, PUT, PATCH, DELETE`): methods a preflight may ask for, upper-cased.
- `CORS_ALLOWED_HEADERS` (default `Authorization, Content-Type`): request headers a preflight may ask for. The
  organization header (`ORGANIZATION_HEADER`) is always allowed, even when this setting is overridden.
- `CORS_EXPOSED_HEADERS` (default `Retry-After`): response headers a page may read.
- `CORS_MAX_AGE` (default `600`, at least 0): seconds a browser caches a preflight answer.

An entry of `CORS_ALLOWED_ORIGINS` is one of:

- An exact origin, `scheme://host[:port]`. Scheme and host are compared in lower case and the default port (80 for
  http, 443 for https) may be left out or given.
- A pattern, `https://*.myapp.pages.dev`. `*` is only ever the whole leftmost host label and matches exactly one
  label: `pr-123.myapp.pages.dev` matches; `a.b.myapp.pages.dev` and `myapp.pages.dev` do not. Scheme and port must
  match as for an exact origin. The part after `*.` needs at least two labels (`https://*.com` is refused).
- `*` alone: any http(s) origin. Start-up logs a warning that every origin is allowed. Other entries listed with it
  are redundant.

Start-up refuses (`ConfigurationError` naming the entry) an entry with no scheme, a scheme other than http or https,
a path (a trailing `/` included), a query, a fragment, user information, an empty port (a trailing `:`), or a `*`
anywhere but the whole leftmost label.

A request `Origin` that is `null`, or is not an http(s) origin in this exact form, never matches, not even `*`.
"""

import logging
from dataclasses import dataclass
from urllib.parse import urlsplit

from bast.errors import ConfigurationError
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


def _rule(entry: str) -> OriginRule:
    parsed = _split(entry) if "://" in entry else None
    if parsed is not None:
        scheme, host, port = parsed
        if "*" not in host:
            return OriginRule(scheme, host, port, False)
        if host.startswith("*.") and "*" not in host[2:] and len(host[2:].split(".")) >= 2 and all(host[2:].split(".")):
            return OriginRule(scheme, host[2:], port, True)
    raise ConfigurationError(
        f"CORS_ALLOWED_ORIGINS entry {entry!r} is not valid: use '*', an origin such as https://app.example.com, "
        "or https://*.example.com (http or https only; no path, query or user information; '*' only as the whole leftmost host label "
        "with at least two labels after it)"
    )


def _join(items: list[str]) -> str:
    return ", ".join(items)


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
    rules = tuple(_rule(entry) for entry in entries if entry != "*")
    if any_origin:
        logger.warning("CORS_ALLOWED_ORIGINS contains '*': every origin may read this app's responses")
    methods = [method.upper() for method in settings.cors_allowed_methods]
    headers = list(settings.cors_allowed_headers)
    if settings.organization_header.lower() not in {header.lower() for header in headers}:
        headers.append(settings.organization_header)
    return CorsConfig(
        rules=rules,
        any_origin=any_origin,
        methods=frozenset(methods),
        headers=frozenset(header.lower() for header in headers),
        allow_methods=_join(methods),
        allow_headers=_join(headers),
        expose_headers=_join(settings.cors_exposed_headers),
        max_age=str(settings.cors_max_age),
    )
