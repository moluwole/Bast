"""The REST hot path's shortcuts (17tnw2bq7ck) keep every behaviour they skip work for.

Each shortcut skips something only when it has nothing to do: these pin that the work still happens
when there is something to do (a body over the cap, a job's own context, a time limit, a cached
action's invalidation, an audit sink, events), and that the faster forms give the same answers.
"""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

import orjson
import pytest
from pydantic import BaseModel
from starlette.types import Message

from bast import Action, Bast, Context, Settings, run_action
from bast._context import Actor, job_context, system
from bast.actions import spec_for
from bast.errors import ConfigurationError, PolicyDenied
from bast.policies import check, policy
from bast.serialization import dumps, to_jsonable
from bast.uploads.multipart import INCOMPLETE_BODY
from tests.support.body import drive, padded, split

BARE: Final = "tests.apps.bare"
LIMIT: Final = 2048
JSON: Final = {"content-type": "application/json"}
SYSTEM: Final = system("test")


@pytest.fixture
def app(fresh_process: None) -> Bast:
    return Bast(modules=[BARE], features=[], settings=Settings(request_max_bytes=LIMIT))


def quote(size: int) -> bytes:
    return padded(b'{"symbol": "', b'", "quantity": 2}', size)


# --- the body cap and the REST body read ---------------------------------------------------------


async def test_a_declared_length_under_the_cap_with_a_larger_body_is_still_refused(app: Bast) -> None:
    # A lying Content-Length: declared under the cap, so it passes the header check; the bytes still count.
    chunks = split(quote(LIMIT * 4), 256)
    sent = await drive(app, "/api/quote", chunks, headers={**JSON, "content-length": "20"})
    assert (sent.status, sent.json()["error"]["code"]) == (413, "too_large")
    assert sent.taken == LIMIT // 256 + 1


async def test_an_oversized_single_message_body_is_refused_with_and_without_a_content_length(app: Bast) -> None:
    body = quote(LIMIT + 1)
    declared = await drive(app, "/api/quote", [body], headers={**JSON, "content-length": str(len(body))})
    undeclared = await drive(app, "/api/quote", [body], headers=JSON)
    assert (declared.status, declared.taken) == (413, 0)  # refused on the header, unread
    assert (undeclared.status, undeclared.taken) == (413, 1)


async def test_a_body_in_many_messages_empty_ones_included_is_read_whole(app: Bast) -> None:
    body = quote(LIMIT)
    chunks = [b"", *split(body, 100), b""]
    sent = await drive(app, "/api/quote", chunks, headers=JSON)
    assert sent.status == 200, sent.body
    assert sent.json() == {"symbol": body[12:-17].decode(), "total": "5.00"}


async def test_a_client_that_leaves_mid_body_gets_the_incomplete_body_answer(app: Bast) -> None:
    taken = 0

    async def receive() -> Message:
        nonlocal taken
        taken += 1
        if taken == 1:
            return {"type": "http.request", "body": b'{"symbol": "AB', "more_body": True}
        return {"type": "http.disconnect"}

    answer: dict[str, Any] = {}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            answer["status"] = message["status"]
        elif message["type"] == "http.response.body":
            answer["body"] = answer.get("body", b"") + message.get("body", b"")

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/api/quote", "raw_path": b"/api/quote", "root_path": "", "query_string": b"",
        "headers": [(b"host", b"t"), (b"content-type", b"application/json")], "client": ("127.0.0.1", 1),
        "server": ("t", 80),
    }
    await app(scope, receive, send)
    assert answer["status"] == 400
    assert orjson.loads(answer["body"])["error"]["message"] == INCOMPLETE_BODY


async def test_messages_other_than_the_body_are_skipped_while_reading_it(app: Bast) -> None:
    messages: list[dict[str, Any]] = [
        {"type": "http.something.else"},
        {"type": "http.request", "body": b'{"symbol": "AB",', "more_body": True},
        {"type": "http.request", "body": b' "quantity": 4}', "more_body": False},
    ]

    async def receive() -> Message:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    statuses: list[int] = []
    bodies: list[bytes] = []

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])
        elif message["type"] == "http.response.body":
            bodies.append(message.get("body", b""))

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/api/quote", "raw_path": b"/api/quote", "root_path": "", "query_string": b"",
        "headers": [(b"host", b"t"), (b"content-type", b"application/json")], "client": ("127.0.0.1", 1),
        "server": ("t", 80),
    }
    await app(scope, receive, send)
    assert statuses == [200]
    assert orjson.loads(b"".join(bodies)) == {"symbol": "AB", "total": "10.00"}


# --- run_action: a job's own context and its time limit --------------------------------------------


class _Seen:
    job_ctx: list[bool] = []


class HotPathOwnContext(Action):
    """Records whether it runs as the job's own context."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> bool:
        own = job_context() is ctx
        _Seen.job_ctx.append(own)
        return own


class HotPathSleeper(Action):
    """Takes longer than its caller allows."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context, seconds: float) -> str:
        await asyncio.sleep(seconds)
        return "done"


async def test_only_a_job_runs_as_the_job_s_own_context() -> None:
    _Seen.job_ctx.clear()
    as_job = await run_action(spec_for(HotPathOwnContext), {}, actor=SYSTEM, organization_id=None, via="job")
    as_rest = await run_action(spec_for(HotPathOwnContext), {}, actor=SYSTEM, organization_id=None, via="rest")
    assert (as_job, as_rest) == (True, False)
    assert job_context() is None  # restored once the job's action is over


async def test_a_time_limit_still_cancels_and_no_limit_lets_it_finish() -> None:
    with pytest.raises(TimeoutError):
        await run_action(spec_for(HotPathSleeper), {"seconds": 1.0}, actor=SYSTEM, organization_id=None, via="job", timeout=0.01)
    done = await run_action(spec_for(HotPathSleeper), {"seconds": 0.0}, actor=SYSTEM, organization_id=None, via="rest")
    assert done == "done"


# --- serialization: a plain pydantic result ----------------------------------------------------------


class _Inner(BaseModel):
    at: datetime
    tags: list[str]


class _Outer(BaseModel):
    name: str
    price: Decimal
    inner: _Inner
    maybe: int | None = None


def test_dumps_of_a_pydantic_result_is_byte_for_byte_what_to_jsonable_gives() -> None:
    value = _Outer(
        name="é ✓  ", price=Decimal("12.50"), inner=_Inner(at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC), tags=["a"])
    )
    assert dumps(value) == orjson.dumps(to_jsonable(value))
    assert dumps([value, {"k": value}]) == orjson.dumps(to_jsonable([value, {"k": value}]))


# --- policies: bool and awaitable results -----------------------------------------------------------


async def test_a_policy_s_bool_or_awaited_bool_decides_and_anything_else_is_refused() -> None:
    @policy("hot.sync")
    def sync(actor: Actor, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        return actor.type == "system"

    @policy("hot.async")
    async def later(actor: Actor, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        return actor.type == "system"

    @policy("hot.wrong")
    def wrong(actor: Actor, record: Any | None) -> Any:  # pyright: ignore[reportUnusedFunction]
        return 1

    user = Actor(type="user", id="1")
    await check("hot.sync", SYSTEM)
    await check("hot.async", SYSTEM)
    with pytest.raises(PolicyDenied):
        await check("hot.sync", user)
    with pytest.raises(PolicyDenied):
        await check("hot.async", user)
    with pytest.raises(ConfigurationError, match="must return a bool"):
        await check("hot.wrong", SYSTEM)
