"""The request body cap: every HTTP request body an app reads, on every door, is capped.

`RequestBodyLimit` is the outermost layer of a `Bast` app. For each HTTP request it puts a `BodyLimit`
in the scope (at `SCOPE_KEY`), starting at `REQUEST_MAX_BYTES`, and hands the app a `receive` that
enforces it:

- On the first `receive()`, before a byte is taken from the server, a `Content-Length` over the limit
  then in force is `TooLarge`. A `Content-Length` that is not plain digits is not trusted: the body is
  counted as it arrives, as is every body, declared or chunked.
- The moment the body received passes the limit, `TooLarge`: the chunk that passes it never reaches
  the app, and nothing after it is taken. A body exactly at the limit is accepted.

A route that takes more (a REST action taking an `Upload`, a multipart GraphQL request, a signed upload
link) calls `allow_body(scope, n)` before it reads; every other route, and any door added later, gets
the default without doing anything. Even a `Content-Length` over every limit is refused only at the
first `receive()`, not before routing, so each door answers in its own shape (the MCP door's JSON-RPC
error); a route that never reads the body never refuses it.

The doors answer `TooLarge` themselves (413 `too_large`, REST's error body; the MCP door's JSON-RPC
error). One that escapes the app is answered here, 413 in REST's error body, when no response has
started; after one has, it is dropped (the answer is already out).

An oversized body is refused before the caller is resolved and before the action pipeline, so it is
never audited.

`BodyLimit` is the counter on its own, for any other stream to cap (WebSocket messages, say).
"""

import sys
from typing import Final

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from bast import _json
from bast.errors import ConfigurationError, TooLarge, public_code
from bast.settings import Settings

SCOPE_KEY: Final = "bast.body_limit"
"""Where the request's `BodyLimit` is kept in the ASGI scope."""


def too_large(max_bytes: int) -> TooLarge:
    """The refusal of a body over `max_bytes`; it names no file or path."""
    return TooLarge(f"The request body is larger than allowed ({max_bytes} bytes)", max_bytes=max_bytes)


class BodyLimit:
    """A byte counter that refuses (`TooLarge`) past `max_bytes`."""

    __slots__ = ("max_bytes", "seen", "started")

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self.seen = 0
        self.started = False
        """Whether reading has begun (the `Content-Length` has been checked)."""

    def add(self, size: int) -> None:
        """Count `size` more bytes; TooLarge once the total passes `max_bytes`."""
        self.seen += size
        if self.seen > self.max_bytes:
            raise too_large(self.max_bytes)


def allow_body(scope: Scope, max_bytes: int) -> None:
    """Let this request's body be up to `max_bytes` (an upload route's own limit); above the ceiling is
    a ValueError (a programming error). Outside a Bast app (no limit in the scope) it does nothing.

    Call it before reading: the `Content-Length` is checked against the limit in force at the first
    `receive()`. Called later (app middleware read the body first), what was read still counts, and
    whatever that middleware read was capped at `REQUEST_MAX_BYTES`: middleware that reads every body
    caps uploads at it too."""
    limit = scope.get(SCOPE_KEY)
    if limit is None:
        return
    assert isinstance(limit, _RequestLimit)
    if max_bytes > limit.ceiling:
        raise ValueError(f"{max_bytes} bytes is over the ceiling of {limit.ceiling} bytes")
    limit.max_bytes = max_bytes


class _RequestLimit(BodyLimit):
    __slots__ = ("ceiling",)

    def __init__(self, max_bytes: int, ceiling: int) -> None:
        # BodyLimit's fields set here, not through super().__init__: one call less on every request.
        self.max_bytes = max_bytes
        self.seen = 0
        self.started = False
        self.ceiling = ceiling


_LONGEST_LENGTH: Final = 18
"""More digits than this is no real body (an exabyte): over every limit, never parsed (`int()` refuses
over 4300 digits, and parsing a long one costs time)."""


def _declared_length(scope: Scope) -> int | None:
    """The request's `Content-Length`, when it is plain digits (one too long to be real: over every
    limit); else None (not trusted: the body is counted as it arrives)."""
    for name, value in scope["headers"]:
        if name == b"content-length":
            if not value.isdigit():
                return None
            return int(value) if len(value) <= _LONGEST_LENGTH else sys.maxsize
    return None


class RequestBodyLimit:
    """The ASGI layer that caps every HTTP request body at `default` bytes, or at what the route
    allows (`allow_body`), never above `ceiling`."""

    def __init__(self, app: ASGIApp, *, default: int, ceiling: int) -> None:
        self.app = app
        self.default = default
        self.ceiling = ceiling

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = _declared_length(scope)
        limit = _RequestLimit(self.default, self.ceiling)
        scope[SCOPE_KEY] = limit

        async def limited() -> Message:
            if not limit.started:
                limit.started = True
                if declared is not None and declared > limit.max_bytes:
                    raise too_large(limit.max_bytes)  # the Content-Length first: nothing is taken
            message = await receive()
            if message["type"] == "http.request":
                # Every body is counted, whatever it declared (a lying Content-Length, a chunked body):
                # `BodyLimit.add`, inlined, as this runs for every message of every request.
                limit.seen += len(message.get("body", b""))
                if limit.seen > limit.max_bytes:
                    raise too_large(limit.max_bytes)
            return message

        started = False

        async def tracked(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited, tracked)
        except TooLarge as exc:
            if not started:
                await _refuse(exc, send)


async def _refuse(exc: TooLarge, send: Send) -> None:
    body = _json.dumps({"error": {"code": public_code(exc.code), "message": str(exc), "details": None}})
    await send(
        {
            "type": "http.response.start",
            "status": exc.status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": body})


def body_limits(settings: Settings, features: frozenset[str]) -> tuple[int, int]:
    """`(default, ceiling)` for an app with `settings` and `features`, checked: `REQUEST_MAX_BYTES` above
    zero and `REQUEST_UPLOAD_MAX_BYTES` not below it (an upload route is never stricter than any other). The ceiling is
    the most any route may allow: the upload limit, or with the `storage` feature a signed upload
    link's `UPLOAD_MAX_BYTES` when that is more."""
    default = settings.request_max_bytes
    if default <= 0:
        raise ConfigurationError("REQUEST_MAX_BYTES must be a positive number of bytes (the largest request body)")
    if settings.request_upload_max_bytes < default:
        raise ConfigurationError(
            "REQUEST_UPLOAD_MAX_BYTES must be at least REQUEST_MAX_BYTES "
            f"({settings.request_upload_max_bytes} < {default}): an upload route is never stricter than any other"
        )
    ceiling = settings.request_upload_max_bytes
    if "storage" in features:
        ceiling = max(ceiling, settings.upload_max_bytes)
    return default, ceiling


__all__ = ["SCOPE_KEY", "BodyLimit", "RequestBodyLimit", "allow_body", "body_limits", "too_large"]

