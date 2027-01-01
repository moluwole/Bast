"""An in-process WebSocket client: drives any ASGI app's WebSocket scope, no server or network.

    async with connect(app, "/realtime", headers={"Origin": "https://shop.example"}) as ws:
        await ws.send_json({"type": "auth"})
        print(await ws.receive_json())

A connection the app refuses (closed before it accepts, or a denial response) raises `WebSocketRejected`
from `connect`; one it closes later raises `WebSocketClosed` from the next receive. Leaving the block
disconnects the client (code 1000) and waits for the app to finish.
"""

import asyncio
import uuid
from collections import deque
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any, Final

from starlette.types import ASGIApp, Message

from bast import _json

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
        await self.send_text(_json.dumps(value).decode())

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
        return _json.loads(await self.receive(timeout=timeout))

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
        self, *, token: str | None = None, api_key: str | None = None, organization: int | str | None = None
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


class GraphQLSubscription:
    """One subscription on a `GraphQLSocket`: its `next` payloads, the `error` that refused its document, or its end.

        sub = await socket.subscribe("subscription { orderCreated { id } }")
        assert (await sub.next())["data"] == {"orderCreated": {"id": 1}}

    A frame is kept as it arrives on the socket (whichever subscription's `next` was reading), so nothing is lost
    to another subscription's wait."""

    __test__ = False

    def __init__(self, socket: "GraphQLSocket", id: str) -> None:
        self._socket = socket
        self.id = id
        self.events: list[dict[str, Any]] = []
        """Every `next` payload (`{"data": ..., "errors"?: ...}`) received, oldest first, taken or not."""
        self.error: list[dict[str, Any]] | None = None
        """The payload of the `error` frame (a list of GraphQL errors) once the server refused the document."""
        self.completed: bool = False
        """True once the subscription has ended: the server's `complete`, or this client's `complete()`."""
        self._pending: deque[dict[str, Any]] = deque()

    def _receive(self, frame: dict[str, Any]) -> None:
        kind = frame.get("type")
        if kind == "next":
            self.events.append(frame["payload"])
        elif kind == "error":
            self.error = frame["payload"]
        elif kind == "complete":
            self.completed = True
        else:
            raise AssertionError(f"Unexpected {kind!r} frame for subscription {self.id!r}: {frame!r}")
        self._pending.append(frame)

    async def next(self, *, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
        """The next `next` payload (`{"data": ..., "errors"?: ...}`). AssertionError, carrying the errors, once the
        server answered `error` (the document was refused), and AssertionError("completed") once it ended;
        TimeoutError when nothing comes within `timeout`; `WebSocketClosed` when the server closed the socket."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            if self._pending:
                frame = self._pending.popleft()
                if frame["type"] == "next":
                    return frame["payload"]
            if self.error is not None:
                raise AssertionError(self.error)
            if self.completed:
                raise AssertionError("completed")
            await self._socket._pump(max(0.0, deadline - loop.time()))  # pyright: ignore[reportPrivateUsage]

    async def no_event(self, *, wait: float = 0.1) -> None:
        """Assert nothing arrives for this subscription (no event, `error` or `complete`) within `wait` seconds."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while True:
            if self._pending:
                raise AssertionError(f"Expected no event, got {self._pending[0]!r}")
            try:
                await self._socket._pump(max(0.0, deadline - loop.time()))  # pyright: ignore[reportPrivateUsage]
            except TimeoutError:
                return

    async def complete(self) -> None:
        """End the subscription from this side (the server answers nothing)."""
        if not self.completed:
            self.completed = True
            await self._socket.send_json({"id": self.id, "type": "complete"})


class GraphQLSocket(TestWebSocket):
    """A `graphql-transport-ws` connection (`TestClient.graphql_socket()`): `init` sends `connection_init`,
    `subscribe` opens a `GraphQLSubscription`. Frames are routed to their subscription by id, and the server's
    `ping` is answered with `pong` while the socket is read."""

    __test__ = False

    def __init__(
        self, inbox: "asyncio.Queue[Message]", outbox: "asyncio.Queue[Message]", task: "asyncio.Task[None]"
    ) -> None:
        super().__init__(inbox, outbox, task)
        self.ack: dict[str, Any] | None = None
        """The `connection_ack` once the connection is acknowledged."""
        self.subscriptions: dict[str, GraphQLSubscription] = {}
        self._reading = asyncio.Lock()
        self._ids = 0
        self._token = uuid.uuid4().hex
        """Names this socket's subscription ids (`<token>-<n>`), so the server's connection holding one is found."""
        self.server_connections: Callable[[], Iterable[Any]] | None = None
        """The server's live connections (set by `TestClient`): what `subscribe` waits on."""

    async def init(self, payload: Mapping[str, Any] | None = None) -> dict[str, Any] | int:
        """Send `connection_init` with `payload` and wait for the answer: the `connection_ack` message (kept as
        `.ack`), or the close code (an `int`) when the server closed the connection instead."""
        message: dict[str, Any] = {"type": "connection_init"}
        if payload is not None:
            message["payload"] = dict(payload)
        await self.send_json(message)
        while True:
            try:
                async with self._reading:
                    frame: dict[str, Any] = await self.receive_json()
            except WebSocketClosed as closed:
                return closed.code
            if frame.get("type") == "ping":
                await self.send_json({"type": "pong"})
            elif frame.get("type") == "connection_ack":
                self.ack = frame
                return frame
            else:
                raise AssertionError(f"Expected connection_ack, got {frame!r}")

    async def subscribe(
        self, document: str, variables: Mapping[str, Any] | None = None, *, operation_name: str | None = None
    ) -> GraphQLSubscription:
        """Start `document` (with `variables`, as given: camelCase JSON). Where the app's side can be seen (a
        socket from `TestClient`), this waits until the server has checked the subscription, so an event caused
        right after is not missed; a refused one returns at once, with its `error` (or `next` and `complete`)."""
        self._ids += 1
        id = f"{self._token}-{self._ids}"
        subscription = GraphQLSubscription(self, id)
        self.subscriptions[id] = subscription
        payload: dict[str, Any] = {"query": document}
        if variables:
            payload["variables"] = dict(variables)
        if operation_name is not None:
            payload["operationName"] = operation_name
        await self.send_json({"id": id, "type": "subscribe", "payload": payload})
        if self.server_connections is not None:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + DEFAULT_TIMEOUT
            while not subscription._pending and not self._ready(id):  # pyright: ignore[reportPrivateUsage]
                if loop.time() >= deadline:
                    raise TimeoutError(f"The server did not check subscription {id} within {DEFAULT_TIMEOUT} s")
                try:
                    await self._pump(0.005)
                except TimeoutError:
                    pass
        return subscription

    def _ready(self, id: str) -> bool:
        """Whether the server's connection holding subscription `id` has checked it."""
        assert self.server_connections is not None
        for connection in self.server_connections():
            stream = getattr(connection, "streams", {}).get(id)
            if stream is not None:
                return bool(stream.ready.is_set())
        return False

    async def _pump(self, timeout: float) -> None:
        """Read one frame and give it to its subscription; TimeoutError when none comes within `timeout`."""
        async with self._reading:
            frame: dict[str, Any] = await self.receive_json(timeout=timeout)
        kind = frame.get("type")
        if kind == "ping":
            await self.send_json({"type": "pong"})
        elif kind == "pong":
            return
        elif (subscription := self.subscriptions.get(str(frame.get("id")))) is not None:
            subscription._receive(frame)  # pyright: ignore[reportPrivateUsage]
        else:
            raise AssertionError(f"Frame for no subscription of this socket: {frame!r}")


@asynccontextmanager
async def connect_graphql(
    app: ASGIApp,
    path: str,
    *,
    headers: HeaderList | None = None,
    client: tuple[str, int] = ("127.0.0.1", 50000),
    timeout: float = DEFAULT_TIMEOUT,
) -> AsyncGenerator[GraphQLSocket]:
    """`connect`, offering `graphql-transport-ws`, answering a `GraphQLSocket`."""
    async with connect(
        app, path, headers=headers, client=client, timeout=timeout, socket=GraphQLSocket, subprotocols=("graphql-transport-ws",)
    ) as socket:
        assert isinstance(socket, GraphQLSocket)
        yield socket
