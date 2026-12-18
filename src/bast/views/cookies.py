"""The cookie sign-in's cookies and CSRF tokens, and what a page request resolves to (no `auth` import: a views app
without accounts uses these too). The rules are in `bast.views.sessions`."""

import base64
import binascii
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final
from urllib.parse import urlsplit

from bast.hooks import Caller
from bast.settings import Settings

SESSION_COOKIE: Final = "__Host-bast_session"
CSRF_COOKIE: Final = "__Host-bast_csrf"
DEV_SESSION_COOKIE: Final = "bast_session"
DEV_CSRF_COOKIE: Final = "bast_csrf"
_LOCAL_HOSTS: Final = frozenset({"localhost", "127.0.0.1", "::1"})
_ID_RE: Final = re.compile(r"[A-Za-z0-9_-]{43}")
"""The shape of a session id (`token_urlsafe(32)`) and of a CSRF secret: 43 url-safe base64 characters."""
TOUCH_EVERY: Final = 60
"""Seconds between two writes of a session's last-seen time, at most (less when the idle timeout is short)."""
MAX_TOKEN_CHARS: Final = 200
"""A longer CSRF token is refused without decoding it."""


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


@dataclass(frozen=True)
class CookieNames:
    """The session and CSRF cookie names, and whether they are `Secure` (see the module docstring)."""

    session: str
    csrf: str
    secure: bool


def cookie_names(settings: Settings) -> CookieNames:
    """`__Host-` names with `Secure`; plain names without it only in `DEBUG` on a plain-http localhost `APP_URL`."""
    parts = urlsplit(settings.app_url)
    local = parts.scheme == "http" and (parts.hostname or "") in _LOCAL_HOSTS
    if settings.debug and local:
        return CookieNames(DEV_SESSION_COOKIE, DEV_CSRF_COOKIE, secure=False)
    return CookieNames(SESSION_COOKIE, CSRF_COOKIE, secure=True)


def cookie_header(name: str, value: str, *, secure: bool, clear: bool = False, max_age: int | None = None) -> str:
    """A `Set-Cookie` value: `HttpOnly; SameSite=Lax; Path=/`, `Secure` when `secure`; `clear` expires it now;
    `max_age` makes it persistent for that many seconds (a remembered sign-in), else it ends with the browser."""
    parts = [f"{name}={'' if clear else value}", "Path=/", "HttpOnly", "SameSite=Lax"]
    if secure:
        parts.append("Secure")
    if max_age is not None and not clear:
        parts.append(f"Max-Age={max_age}")
    if clear:
        parts.extend(["Max-Age=0", "Expires=Thu, 01 Jan 1970 00:00:00 GMT"])
    return "; ".join(parts)


def new_secret() -> str:
    """A fresh 256-bit random value in url-safe base64 (43 characters): a session id or a CSRF secret."""
    return secrets.token_urlsafe(32)


def is_secret_shape(value: str | None) -> bool:
    return value is not None and _ID_RE.fullmatch(value) is not None


def hash_id(session_id: str) -> str:
    """The sha256 hex of a session id: all the server stores of it."""
    return hashlib.sha256(session_id.encode()).hexdigest()


@dataclass(frozen=True)
class SessionRecord:
    """What the server keeps of one session."""

    token_hash: str
    user_id: int
    generation: int
    organization_id: int | None
    csrf_secret: str
    last_seen_at: datetime
    expires_at: datetime
    remembered: bool = False
    """Signed in with "keep me signed in": exempt from the idle timeout, it lasts until `expires_at`."""

    def expired(self, now: datetime, idle_timeout: int) -> bool:
        """Past its absolute expiry, or (unless `remembered`) unused for `idle_timeout` seconds."""
        if _aware(self.expires_at) <= now:
            return True
        return not self.remembered and _aware(self.last_seen_at) + timedelta(seconds=idle_timeout) <= now

    def needs_touch(self, now: datetime, idle_timeout: int) -> bool:
        """Whether its last-seen time is stale enough to write again (see `TOUCH_EVERY`)."""
        every = min(TOUCH_EVERY, max(1, idle_timeout // 4))
        return _aware(self.last_seen_at) + timedelta(seconds=every) <= now


@dataclass(frozen=True)
class SignedInUser:
    """The signed-in user a page shows: `page.user`, and `current_user` in templates."""

    id: int
    email: str
    name: str


@dataclass(frozen=True)
class Resolved:
    """Who a page request is from (`resolve`)."""

    caller: Caller
    user: SignedInUser | None = None
    session: SessionRecord | None = None
    """The live session; None for an anonymous visitor."""
    ended: str | None = None
    """The token hash of a presented session that has ended: deleted after the request, and its cookie cleared."""
    clear_cookie: bool = False


ANONYMOUS_VISITOR: Final = Resolved(Caller())


def mask(secret: str) -> str:
    """A form token for `secret`: a fresh random pad, then the secret XORed with it, so the token differs on every
    page (no compression side channel can read the secret off the page)."""
    raw = _decode(secret)
    pad = secrets.token_bytes(len(raw))
    return _encode(pad + bytes(a ^ b for a, b in zip(raw, pad, strict=True)))


def token_matches(token: str | None, secret: str | None) -> bool:
    """Whether the form token `token` was made from `secret` (constant time)."""
    if token is None or secret is None or len(token) > MAX_TOKEN_CHARS:
        return False
    try:
        raw = _decode(token)
        expected = _decode(secret)
    except ValueError:
        return False
    half = len(raw) // 2
    if len(raw) != 2 * len(expected) or half == 0:
        return False
    pad, masked = raw[:half], raw[half:]
    unmasked = bytes(a ^ b for a, b in zip(masked, pad, strict=True))
    return hmac.compare_digest(unmasked, expected)


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode(text: str) -> bytes:
    raw: bytes | None = None
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        pass
    # Raised outside the `except`: no __context__ or __cause__ (the token text).
    # tests/views/test_exception_context.py checks it.
    if raw is None:
        raise ValueError("not a token")
    return raw


