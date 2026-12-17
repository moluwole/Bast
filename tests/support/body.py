"""Driving an app with a body sent in chunks, counting how much of it the app took (the body cap tests)."""

from dataclasses import dataclass, field
from typing import Any

from starlette.types import ASGIApp, Message

from bast import _json


@dataclass
class Sent:
    """What the app answered, and how many of the body's chunks it took."""

    status: int = 0
    headers: dict[str, str] = field(default_factory=lambda: {})
    body: bytes = b""
    taken: int = 0

    def json(self) -> Any:
        return _json.loads(self.body)


async def drive(
    app: ASGIApp, path: str, chunks: list[bytes], *, headers: dict[str, str] | None = None, method: str = "POST"
) -> Sent:
    """Send `chunks` to `app` one message each (`more_body` until the last), with `headers`; no
    `Content-Length` unless given. `Sent.taken` counts the chunks the app took."""
    sent = Sent()

    async def receive() -> Message:
        if sent.taken < len(chunks):
            sent.taken += 1
            return {"type": "http.request", "body": chunks[sent.taken - 1], "more_body": sent.taken < len(chunks)}
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            sent.status = message["status"]
            sent.headers = {k.decode().lower(): v.decode() for k, v in message.get("headers", [])}
        elif message["type"] == "http.response.body":
            sent.body += message.get("body", b"")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"testserver"), *((k.lower().encode(), v.encode()) for k, v in (headers or {}).items())],
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
    }
    await app(scope, receive, send)
    return sent


def padded(prefix: bytes, suffix: bytes, size: int) -> bytes:
    """`prefix + b"x" * n + suffix`, exactly `size` bytes long."""
    body = prefix + b"x" * (size - len(prefix) - len(suffix)) + suffix
    assert len(body) == size
    return body


def split(body: bytes, size: int) -> list[bytes]:
    """`body` in chunks of `size` bytes."""
    return [body[i : i + size] for i in range(0, len(body), size)]
