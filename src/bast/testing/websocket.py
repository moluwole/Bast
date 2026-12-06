"""An in-process WebSocket client: drives any ASGI app's WebSocket scope, no server or network.

    async with connect(app, "/realtime", headers={"Origin": "https://shop.example"}) as ws:
        await ws.send_json({"type": "auth"})
        print(await ws.receive_json())

A connection the app refuses (closed before it accepts, or a denial response) raises `WebSocketRejected`
from `connect`; one it closes later raises `WebSocketClosed` from the next receive. Leaving the block
disconnects the client (code 1000) and waits for the app to finish.
"""

import asyncio
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from typing import Any, Final

import orjson
from starlette.types import ASGIApp, Message

DEFAULT_TIMEOUT: Final = 5.0
"""Seconds `receive_*` waits for a message before TimeoutError."""


class WebSocketRejected(Exception):
    """The app refused the connection: `code` when it closed before accepting, `status` (and `body`) when it
    sent a denial response."""

    def __init__(self, *, code: int | None = None, reason: str = "", status: int | None = None, body: bytes = b"") -> None:
        super().__init__(f"WebSocket refused (close code {code}, HTTP status {status})")
        self.code = code
        self.reason = reason
        self.status = status
        self.body = body


class WebSocketClosed(Exception):
    """The app closed an accepted connection with `code` and `reason`."""

    def __init__(self, code: int, reason: str = "") -> None:
        super().__init__(f"WebSocket closed with code {code}: {reason}")
        self.code = code
        self.reason = reason


class TestWebSocket:
    """One open connection (see the module docstring)."""

    __test__ = False  # not a pytest test class

    def __init__(self, inbox: "asyncio.Queue[Message]", outbox: "asyncio.Queue[Message]") -> None:
        self._inbox = inbox  # to the app
        self._outbox = outbox  # from the app
        self.close_code: int | None = None
        """The code the app closed with, once it has."""
        self.close_reason: str = ""

    async def send_text(self, text: str) -> None:
        await self._inbox.put({"type": "websocket.receive", "text": text})

    async def send_bytes(self, data: bytes) -> None:
        await self._inbox.put({"type": "websocket.receive", "bytes": data})

    async def send_json(self, value: Any) -> None:
        await self.send_text(orjson.dumps(value).decode())

    async def receive(self, *, timeout: float = DEFAULT_TIMEOUT) -> str | bytes:
        """The next message the app sends; `WebSocketClosed` once it has closed, TimeoutError after `timeout`."""
        if self.close_code is not None:
            raise WebSocketClosed(self.close_code, self.close_reason)
        message = await asyncio.wait_for(self._outbox.get(), timeout)
        if message["type"] == "websocket.close":
            self.close_code = int(message.get("code", 1000))
            self.close_reason = str(message.get("reason") or "")
            raise WebSocketClosed(self.close_code, self.close_reason)
        if message["type"] != "websocket.send":
            raise RuntimeError(f"Unexpected ASGI message from the app: {message['type']}")
        text = message.get("text")
        return text if text is not None else bytes(message.get("bytes") or b"")

    async def receive_text(self, *, timeout: float = DEFAULT_TIMEOUT) -> str:
        received = await self.receive(timeout=timeout)
        return received if isinstance(received, str) else received.decode()

    async def receive_json(self, *, timeout: float = DEFAULT_TIMEOUT) -> Any:
        return orjson.loads(await self.receive(timeout=timeout))

    async def closed(self, *, timeout: float = DEFAULT_TIMEOUT) -> int:
        """Wait for the app to close the connection, skipping any message before it; its close code."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            try:
                await self.receive(timeout=max(0.0, deadline - loop.time()))
            except WebSocketClosed as exc:
                return exc.code


@asynccontextmanager
async def connect(
    app: ASGIApp,
    path: str,
    *,
    headers: Mapping[str, str] | None = None,
    client: tuple[str, int] = ("127.0.0.1", 50000),
    timeout: float = DEFAULT_TIMEOUT,
) -> AsyncGenerator[TestWebSocket]:
    """Open a WebSocket to `app` at `path` with `headers` (see the module docstring)."""
    inbox: asyncio.Queue[Message] = asyncio.Queue()
    outbox: asyncio.Queue[Message] = asyncio.Queue()
    scope: dict[str, Any] = {
        "type": "websocket",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "scheme": "ws",
        "server": ("testserver", 80),
        "client": client,
        "root_path": "",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in (headers or {}).items()],
        "subprotocols": [],
        "extensions": {"websocket.http.response": {}},
        "state": {},
    }

    async def receive() -> Message:
        return await inbox.get()

    async def send(message: Message) -> None:
        await outbox.put(message)

    async def serve() -> None:
        await app(scope, receive, send)

    task = asyncio.create_task(serve())
    await inbox.put({"type": "websocket.connect"})
    try:
        first = await asyncio.wait_for(outbox.get(), timeout)
        if first["type"] == "websocket.close":
            raise WebSocketRejected(code=int(first.get("code", 1000)), reason=str(first.get("reason") or ""))
        if first["type"] == "websocket.http.response.start":
            status = int(first["status"])
            body = b""
            while True:
                part = await asyncio.wait_for(outbox.get(), timeout)
                body += bytes(part.get("body", b""))
                if not part.get("more_body", False):
                    break
            raise WebSocketRejected(status=status, body=body)
        if first["type"] != "websocket.accept":
            raise RuntimeError(f"Unexpected ASGI message from the app: {first['type']}")
        yield TestWebSocket(inbox, outbox)
    finally:
        await inbox.put({"type": "websocket.disconnect", "code": 1000})
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout)
        except TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        except Exception:
            pass  # the app's own error after the client left: its server would log it
