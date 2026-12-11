"""An in-process WebSocket client: drives any ASGI app's WebSocket scope, no server or network.

    async with connect(app, "/realtime", headers={"Origin": "https://shop.example"}) as ws:
        await ws.send_json({"type": "auth"})
        print(await ws.receive_json())

A connection the app refuses (closed before it accepts, or a denial response) raises `WebSocketRejected`
from `connect`; one it closes later raises `WebSocketClosed` from the next receive. Leaving the block
disconnects the client (code 1000) and waits for the app to finish.
"""

import asyncio
from collections.abc import AsyncGenerator, Mapping, Sequence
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

    def __init__(
        self, inbox: "asyncio.Queue[Message]", outbox: "asyncio.Queue[Message]", task: "asyncio.Task[None]"
    ) -> None:
        self._inbox = inbox  # to the app
        self._outbox = outbox  # from the app
        self._task = task
        self.subprotocol: str | None = None
        """The subprotocol the app accepted the connection with (one of `connect`'s `subprotocols`), or None."""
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
        message = await _next(self._task, self._outbox, timeout)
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


type HeaderList = Mapping[str, str] | Sequence[tuple[str, str]]


@asynccontextmanager
async def connect(
    app: ASGIApp,
    path: str,
    *,
    headers: HeaderList | None = None,
    client: tuple[str, int] = ("127.0.0.1", 50000),
    timeout: float = DEFAULT_TIMEOUT,
    socket: type[TestWebSocket] = TestWebSocket,
    subprotocols: Sequence[str] = (),
) -> AsyncGenerator[TestWebSocket]:
    """Open a WebSocket to `app` at `path` (a query string after `?` is split off) with `headers` (a mapping,
    or `(name, value)` pairs for a header sent more than once), offering `subprotocols` (the one the app
    accepts is the socket's `subprotocol`). An exception the app raises is raised here:
    from `connect` when it comes before the app answers, else on leaving the block."""
    route, _, query = path.partition("?")
    pairs = list(headers.items()) if isinstance(headers, Mapping) else list(headers or ())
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
        "path": route,
        "raw_path": route.encode(),
        "query_string": query.encode(),
        "headers": [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in pairs],
        "subprotocols": list(subprotocols),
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
        first = await _next(task, outbox, timeout)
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
        opened = socket(inbox, outbox, task)
        opened.subprotocol = first.get("subprotocol")
        yield opened
    except BaseException:
        await _stop(task)  # the block's own error wins; the app's, if any, is dropped with it
        raise
    await inbox.put({"type": "websocket.disconnect", "code": 1000})
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout)
    except TimeoutError:
        await _stop(task)
        raise RuntimeError(f"The app did not finish within {timeout} s of the client disconnecting") from None
    except BaseException:
        await _stop(task)
        raise


async def _next(task: "asyncio.Task[None]", outbox: "asyncio.Queue[Message]", timeout: float) -> Message:
    """The app's next message; its own exception if it fails before sending one; TimeoutError after `timeout`."""
    if not outbox.empty():
        return outbox.get_nowait()
    getter = asyncio.ensure_future(outbox.get())
    try:
        done, _ = await asyncio.wait({getter, task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        getter.cancel()
        raise
    if getter in done:
        return getter.result()
    getter.cancel()
    if task in done:
        if not outbox.empty():  # its last message, put in the same loop turn as it finished
            return outbox.get_nowait()
        task.result()  # raises the app's exception
        raise RuntimeError("The app finished without sending another WebSocket message")
    raise TimeoutError(f"The app sent no WebSocket message within {timeout} s")


async def _stop(task: "asyncio.Task[None]") -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


class RealtimeSocket(TestWebSocket):
    """A connection to the realtime door (`TestClient.websocket()`), with its messages as calls: `auth`,
    `call`, `subscribe`, `unsubscribe` and `ping` answer the server's reply to them. Publications (`message`)
    arriving meanwhile are kept, in order, for `next_message`. `ready` is the `ready` message once authenticated."""

    __test__ = False

    def __init__(
        self, inbox: "asyncio.Queue[Message]", outbox: "asyncio.Queue[Message]", task: "asyncio.Task[None]"
    ) -> None:
        super().__init__(inbox, outbox, task)
        self.ready: dict[str, Any] = {}
        self.messages: list[dict[str, Any]] = []
        """Publications received while waiting for another answer, oldest first."""
        self._ids = 0

    def _next_id(self, prefix: str) -> str:
        self._ids += 1
        return f"{prefix}{self._ids}"

    async def auth(
        self, *, token: str | None = None, api_key: str | None = None, organization: int | None = None
    ) -> dict[str, Any]:
        """Send `auth`; the answer (`ready`, kept as `.ready`, or an `error`)."""
        sent: dict[str, Any] = {"type": "auth"}
        for name, value in (("token", token), ("api_key", api_key), ("organization", organization)):
            if value is not None:
                sent[name] = value
        await self.send_json(sent)
        answer = await self._answer(None)
        if answer["type"] == "ready":
            self.ready = answer
        return answer

    async def call(self, action: str, input: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Run `action`; the `result` or `error` message answering it."""
        id = self._next_id("c")
        await self.send_json({"type": "call", "id": id, "action": action, "input": dict(input or {})})
        return await self._answer(id)

    async def subscribe(self, channel: str) -> dict[str, Any]:
        id = self._next_id("s")
        await self.send_json({"type": "subscribe", "id": id, "channel": channel})
        return await self._answer(id)

    async def unsubscribe(self, channel: str) -> dict[str, Any]:
        id = self._next_id("u")
        await self.send_json({"type": "unsubscribe", "id": id, "channel": channel})
        return await self._answer(id)

    async def ping(self, id: str | None = None) -> dict[str, Any]:
        await self.send_json({"type": "ping"} if id is None else {"type": "ping", "id": id})
        return await self._answer(id)

    async def next_message(self, *, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
        """The next publication (`{"type": "message", ...}`), kept or new; TimeoutError when none comes."""
        if self.messages:
            return self.messages.pop(0)
        while True:
            received = await self.receive_json(timeout=timeout)
            if received.get("type") == "message":
                return received
            raise AssertionError(f"Expected a publication, got {received!r}")

    async def no_message(self, *, wait: float = 0.1) -> None:
        """Assert no publication arrives within `wait` seconds."""
        if self.messages:
            raise AssertionError(f"Expected no publication, got {self.messages[0]!r}")
        try:
            received = await self.receive_json(timeout=wait)
        except TimeoutError:
            return
        raise AssertionError(f"Expected no publication, got {received!r}")

    async def _answer(self, id: str | None) -> dict[str, Any]:
        while True:
            received: dict[str, Any] = await self.receive_json()
            if received.get("type") == "message":
                self.messages.append(received)
                continue
            if received.get("id") == id or (id is None and received.get("type") in ("ready", "error", "pong")):
                return received
            raise AssertionError(f"Expected the answer to {id!r}, got {received!r}")


@asynccontextmanager
async def connect_realtime(
    app: ASGIApp,
    path: str,
    *,
    headers: HeaderList | None = None,
    client: tuple[str, int] = ("127.0.0.1", 50000),
    timeout: float = DEFAULT_TIMEOUT,
) -> AsyncGenerator[RealtimeSocket]:
    """`connect`, answering a `RealtimeSocket`."""
    async with connect(app, path, headers=headers, client=client, timeout=timeout, socket=RealtimeSocket) as socket:
        assert isinstance(socket, RealtimeSocket)
        yield socket
