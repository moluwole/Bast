"""The request body cap (`bast.body_limit`): the layer on its own, driven with a scripted `receive`, and
the startup check of its settings."""

from typing import Any

import orjson
import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import Message, Receive, Scope, Send

from bast import Settings
from bast.body_limit import BodyLimit, RequestBodyLimit, allow_body, body_limits
from bast.errors import ConfigurationError, TooLarge

LIMIT = 100


class Client:
    """A scripted client: `chunks` delivered one `http.request` message at a time, counted as taken."""

    def __init__(self, chunks: list[bytes], headers: dict[str, str] | None = None, method: str = "POST") -> None:
        self.chunks = list(chunks)
        self.taken = 0
        self.headers = headers or {}
        self.method = method
        self.sent: list[Message] = []

    def scope(self) -> Scope:
        return {
            "type": "http",
            "method": self.method,
            "path": "/",
            "headers": [(k.lower().encode(), v.encode()) for k, v in self.headers.items()],
            "query_string": b"",
        }

    async def receive(self) -> Message:
        if self.taken < len(self.chunks):
            chunk = self.chunks[self.taken]
            self.taken += 1
            return {"type": "http.request", "body": chunk, "more_body": self.taken < len(self.chunks)}
        return {"type": "http.disconnect"}

    async def send(self, message: Message) -> None:
        self.sent.append(message)

    @property
    def status(self) -> int:
        return next(m["status"] for m in self.sent if m["type"] == "http.response.start")

    @property
    def body(self) -> Any:
        return orjson.loads(b"".join(m.get("body", b"") for m in self.sent if m["type"] == "http.response.body"))


async def echo_length(scope: Scope, receive: Receive, send: Send) -> None:
    """An app that reads the whole body and answers its length."""
    try:
        body = await Request(scope, receive).body()
    except TooLarge as exc:
        await JSONResponse({"refused": exc.code}, 413)(scope, receive, send)
        return
    await JSONResponse({"length": len(body)})(scope, receive, send)


async def run(client: Client, app: Any = echo_length, *, default: int = LIMIT, ceiling: int = 1000) -> None:
    await RequestBodyLimit(app, default=default, ceiling=ceiling)(client.scope(), client.receive, client.send)


async def test_a_declared_length_over_the_limit_is_refused_before_a_byte_is_read() -> None:
    client = Client([b"x" * 60, b"x" * 60], {"content-length": "120"})
    await run(client)
    assert (client.status, client.body, client.taken) == (413, {"refused": "too_large"}, 0)


async def test_a_streamed_body_is_refused_at_the_chunk_that_passes_the_limit() -> None:
    client = Client([b"x" * 60, b"x" * 60, b"x" * 60, b"x" * 60])
    await run(client)
    assert (client.status, client.taken) == (413, 2)  # the rest is never taken


async def test_a_body_exactly_at_the_limit_is_accepted() -> None:
    declared = Client([b"x" * 50, b"x" * 50], {"content-length": "100"})
    streamed = Client([b"x" * 50, b"x" * 50])
    await run(declared)
    await run(streamed)
    assert [(c.status, c.body) for c in (declared, streamed)] == [(200, {"length": 100})] * 2


async def test_a_lying_content_length_is_still_counted() -> None:
    client = Client([b"x" * 60, b"x" * 60], {"content-length": "10"})
    await run(client)
    assert (client.status, client.taken) == (413, 2)


@pytest.mark.parametrize("length", ["abc", "-5", "1e3", " ", "10, 20"])
async def test_a_malformed_content_length_is_ignored_and_the_body_counted(length: str) -> None:
    small = Client([b"x" * 10], {"content-length": length})
    large = Client([b"x" * 60, b"x" * 60], {"content-length": length})
    await run(small)
    await run(large)
    assert (small.status, large.status) == (200, 413)


@pytest.mark.parametrize("digits", [20, 5000])
async def test_a_content_length_too_long_to_be_real_is_refused_unread(digits: int) -> None:
    client = Client([b"x"], {"content-length": "9" * digits})
    await run(client)
    assert (client.status, client.body, client.taken) == (413, {"refused": "too_large"}, 0)


async def test_a_declared_length_over_the_ceiling_is_refused_by_the_door_unread() -> None:
    # Not before routing: the door answers in its own shape (the MCP door's JSON-RPC error, say).
    client = Client([b"x"], {"content-length": "1001"})
    await run(client)
    assert (client.status, client.body, client.taken) == (413, {"refused": "too_large"}, 0)


async def test_a_route_may_raise_its_limit_before_it_reads() -> None:
    async def upload(scope: Scope, receive: Receive, send: Send) -> None:
        allow_body(scope, 500)
        await echo_length(scope, receive, send)

    accepted = Client([b"x" * 200, b"x" * 200], {"content-length": "400"})
    refused = Client([b"x" * 300, b"x" * 300])
    await run(accepted, upload)
    await run(refused, upload)
    assert (accepted.status, accepted.body, refused.status, refused.taken) == (200, {"length": 400}, 413, 2)


async def test_raising_the_limit_after_reading_began_counts_what_was_read() -> None:
    # App middleware may read (part of) the body before the route raises its limit: the bytes it took
    # under the default still count, and the rest is capped at the route's limit.
    async def late(scope: Scope, receive: Receive, send: Send) -> None:
        first = await receive()
        allow_body(scope, 150)
        await echo_length(scope, receive, send)
        assert first["body"] == b"x" * 60

    taken = Client([b"x" * 60, b"x" * 60])
    refused = Client([b"x" * 60, b"x" * 60, b"x" * 60])
    await run(taken, late)
    await run(refused, late)
    assert (taken.status, refused.status) == (200, 413)


async def test_a_limit_over_the_ceiling_is_refused() -> None:
    async def greedy(scope: Scope, receive: Receive, send: Send) -> None:
        with pytest.raises(ValueError, match="ceiling"):
            allow_body(scope, 1001)
        await JSONResponse({})(scope, receive, send)

    client = Client([b"x"])
    await run(client, greedy)
    assert client.status == 200


def test_allow_body_outside_the_layer_does_nothing() -> None:
    allow_body({"type": "http"}, 500)


async def test_an_escaped_too_large_is_answered_413_in_the_bast_shape() -> None:
    async def careless(scope: Scope, receive: Receive, send: Send) -> None:
        await Request(scope, receive).body()  # lets TooLarge escape

    client = Client([b"x" * 60, b"x" * 60])
    await run(client, careless)
    assert client.status == 413
    assert client.body == {
        "error": {"code": "too_large", "message": "The request body is larger than allowed (100 bytes)", "details": None}
    }


async def test_a_too_large_after_the_response_started_is_not_reraised() -> None:
    async def streaming(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await Request(scope, receive).body()

    client = Client([b"x" * 60, b"x" * 60])
    await run(client, streaming)  # nothing raised: the answer already went out
    assert client.status == 200


async def test_a_disconnect_before_any_body_passes_through() -> None:
    messages: list[Message] = []

    async def listener(scope: Scope, receive: Receive, send: Send) -> None:
        messages.append(await receive())
        await JSONResponse({})(scope, receive, send)

    client = Client([], {"content-length": "0"}, method="GET")
    await run(client, listener)
    assert messages == [{"type": "http.disconnect"}]


async def test_other_scopes_pass_through_untouched() -> None:
    seen: list[Scope] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope)

    scope: Scope = {"type": "lifespan"}
    await RequestBodyLimit(app, default=1, ceiling=1)(scope, Client([]).receive, Client([]).send)
    assert seen == [scope] and "bast.body_limit" not in scope


def test_the_counter_alone_refuses_past_its_limit() -> None:
    limit = BodyLimit(10)
    limit.add(10)
    with pytest.raises(TooLarge, match=r"\(10 bytes\)"):
        limit.add(1)


# --- settings ------------------------------------------------------------------------------------


def test_the_default_limit_is_one_mebibyte() -> None:
    assert Settings().request_max_bytes == 1024 * 1024


def test_the_limits_come_from_the_settings() -> None:
    settings = Settings(request_max_bytes=2000, request_upload_max_bytes=5000, upload_max_bytes=9000)
    assert body_limits(settings, frozenset()) == (2000, 5000)
    assert body_limits(settings, frozenset({"storage"})) == (2000, 9000)  # a signed upload link may take more


@pytest.mark.parametrize("value", [0, -1])
def test_a_limit_must_be_above_zero(value: int) -> None:
    with pytest.raises(ConfigurationError, match="REQUEST_MAX_BYTES"):
        body_limits(Settings(request_max_bytes=value), frozenset())


def test_the_upload_limit_may_not_be_below_the_plain_one() -> None:
    with pytest.raises(ConfigurationError, match="REQUEST_UPLOAD_MAX_BYTES"):
        body_limits(Settings(request_max_bytes=2000, request_upload_max_bytes=1999), frozenset())


# --- in an app -----------------------------------------------------------------------------------

BARE = "tests.apps.bare"


class _Snoop:
    """App middleware that reads the whole body itself, letting any error escape."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] == "POST":
            await Request(scope, receive).body()
        await self.app(scope, receive, send)


@pytest.mark.parametrize("value", [{"request_max_bytes": 0}, {"request_max_bytes": 20, "request_upload_max_bytes": 10}])
def test_an_app_checks_its_limits_at_startup(value: dict[str, int], fresh_process: None) -> None:
    from bast import Bast

    with pytest.raises(ConfigurationError, match="REQUEST_"):
        Bast(modules=[BARE], features=[], settings=Settings(**value))


async def test_a_body_read_by_app_middleware_is_capped_too(fresh_process: None) -> None:
    import httpx

    from bast import Bast, Middleware

    app = Bast(modules=[BARE], features=[], settings=Settings(request_max_bytes=100), middleware=[Middleware(_Snoop)])

    async def chunks() -> Any:
        for _ in range(4):
            yield b"x" * 60

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/quote", content=chunks(), headers={"content-type": "application/json"})
    assert (response.status_code, response.json()["error"]["code"]) == (413, "too_large")


async def test_a_body_over_every_limit_still_gets_cors_headers(fresh_process: None) -> None:
    # Refused by the door, not before routing: the app's own layers (CORS, request metrics) see it.
    from bast import Bast

    origin = "https://spa.example"
    app = Bast(modules=[BARE], features=[], settings=Settings(request_max_bytes=100, cors_allowed_origins=[origin]))
    client = Client([b"{}"], {"content-length": str(50 * 1024 * 1024), "origin": origin, "content-type": "application/json"})
    scope = client.scope()
    scope["path"] = "/api/quote"
    await app(scope, client.receive, client.send)
    start = next(m for m in client.sent if m["type"] == "http.response.start")
    assert (client.status, client.taken) == (413, 0)
    assert (b"access-control-allow-origin", origin.encode()) in start["headers"]
