"""The four AI errors are answered the same way on every door: REST, GraphQL, the MCP tool door and realtime.

REST's answers (`bast.rest.error_response`) are the model: the code, the status, `Retry-After` only for
`ai_unavailable` and only when the model said when; and `ai_invalid_answer`, a server error, shows nothing
of what the model wrote.
"""

import logging
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from bast import Bast, Settings
from bast.ai.driver import RateLimitedError, RefusedError
from bast.ai.drivers.fake import FakeDriver
from bast.testing import ALL_DOORS, Result, TestClient, Via
from bast.testing.ai import fake_ai
from bast.testing.database import create_tables, drop_tables, test_database_url
from tests.ai.usage_app import STARVED_POOL, SECRET, config_package, holding_the_only_connection, in_org, reply
from bast.database import engine as bast_db

import sys

APP = "tests.apps.ai_doors"
FEATURES = ("database", "ai", "mcp", "realtime")
DOORS = pytest.mark.parametrize("door", ALL_DOORS)
REST_SHAPED: tuple[Via, ...] = ("rest", "tool", "websocket")
INTERNAL_MESSAGE = "Internal server error"


@pytest.fixture
def limit() -> Decimal | None:
    return None


@pytest.fixture
def pool() -> dict[str, Any]:
    """Pool settings for the app: the defaults unless a test asks for others."""
    return {}


@pytest.fixture
async def client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None, limit: Decimal | None, pool: dict[str, Any]
) -> AsyncIterator[TestClient]:
    sys.modules.pop(APP, None)
    package = config_package(tmp_path, monkeypatch, FEATURES, free=False)
    (tmp_path / package / "ai.py").write_text(
        "from pydantic import SecretStr\n"
        'providers = {"main": {"driver": "fake", "api_key": SecretStr("sk-test-123")}}\n'
        'models = {"default": {"provider": "main", "model": "m-1", "retries": 0,\n'
        '                      "price": {"input": 4, "output": 20}}}\n'
    )
    settings = Settings(
        app_key=SECRET,
        ai_model="default",
        ai_usage_limit=limit,
        database_url=test_database_url(tmp_path),
        realtime_broker="memory",
        **pool,
    )
    app = Bast(modules=[APP], features=list(FEATURES), settings=settings, config_package=package)
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as running:
            yield running
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


@pytest.fixture
def fake(client: TestClient) -> Iterator[FakeDriver]:
    with fake_ai(client.app) as driver:
        yield driver


def _details(result: Result) -> dict[str, Any]:
    details: object = result.details
    return cast(dict[str, Any], details) if isinstance(details, dict) else {}


async def _use_up_the_limit(fake: FakeDriver) -> None:
    from bast import ai

    fake.script(reply(input=1000, output=1000))
    async with in_org(None):
        await ai.generate("hi")  # starts under the limit and ends over it: the next call is refused


@pytest.mark.parametrize("limit", [Decimal("0.00003")])
@DOORS
async def test_limit_reached_on_every_door(client: TestClient, fake: FakeDriver, door: Via) -> None:
    await _use_up_the_limit(fake)
    result = await client.call("summarise", {"text": "x"}, via=door)
    assert result.error == "ai_limit_reached"
    if door == "rest":
        assert result.status == 429
        assert "Retry-After" not in result.raw.headers  # pyright: ignore[reportOptionalMemberAccess]
        assert result.raw.json() == {"error": {"code": "ai_limit_reached", "message": result.message, "details": None}}  # pyright: ignore[reportOptionalMemberAccess]
    assert "retry_after" not in _details(result)
    assert len(fake.requests) == 1  # only the one that used the limit up reached the model


@DOORS
async def test_unavailable_on_every_door(
    client: TestClient, fake: FakeDriver, door: Via, caplog: pytest.LogCaptureFixture
) -> None:
    fake.script(RateLimitedError("x", retry_after=7))
    with caplog.at_level(logging.WARNING):
        result = await client.call("summarise", {"text": "x"}, via=door)
    assert result.error == "ai_unavailable"
    if door == "rest":
        assert result.status == 503
        assert result.raw.headers["Retry-After"] == "7"  # pyright: ignore[reportOptionalMemberAccess]
    if door in REST_SHAPED[1:]:
        assert result.details == {"retry_after": 7}
    if door == "graphql":
        assert result.raw is not None
        [error] = result.raw.json()["errors"]
        assert error["extensions"]["retryAfter"] == 7
    assert "database was busy" not in caplog.text


ON_SQLITE = test_database_url(Path(".")).startswith("sqlite")


@pytest.mark.skipif(ON_SQLITE, reason="server databases: SQLite keeps its own pool")
@pytest.mark.parametrize("pool", [STARVED_POOL])
@pytest.mark.parametrize("limit", [Decimal(5)])
async def test_a_starved_pool_at_the_check_is_a_503_over_rest(
    client: TestClient, fake: FakeDriver, caplog: pytest.LogCaptureFixture
) -> None:
    """Quinn M1 (R51): a limit check that cannot get a pooled connection is answered 503 `ai_unavailable` with
    `Retry-After`, as an outage of the store, not a 500 logged as a bug in Bast."""
    from bast.ai.usage_store import OUTAGE_RETRY_AFTER

    fake.script(reply())
    async with holding_the_only_connection():
        result = await client.call("summarise", {"text": "x"}, via="rest")
    assert (result.status, result.error) == (503, "ai_unavailable")
    assert result.raw.headers["Retry-After"] == str(OUTAGE_RETRY_AFTER)  # pyright: ignore[reportOptionalMemberAccess]
    assert fake.requests == []
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert [r.getMessage() for r in caplog.records if r.name == "bast.ai.usage_store"] == [
        "AI usage store (database) unavailable during a limit check (TimeoutError): the call is refused"
    ]


@DOORS
async def test_unavailable_without_a_wait_has_no_retry_after(client: TestClient, fake: FakeDriver, door: Via) -> None:
    fake.script(RateLimitedError("x"))
    result = await client.call("summarise", {"text": "x"}, via=door)
    assert result.error == "ai_unavailable"
    if door == "rest":
        assert "Retry-After" not in result.raw.headers  # pyright: ignore[reportOptionalMemberAccess]
    assert "retry_after" not in _details(result)


REFUSED_TEXT = "the-providers-refusal-text"
REFUSAL_CATEGORY = "the-refusal-category"


@DOORS
async def test_refused_on_every_door(client: TestClient, fake: FakeDriver, door: Via) -> None:
    fake.script(RefusedError(REFUSED_TEXT, category=REFUSAL_CATEGORY))
    result = await client.call("summarise", {"text": "x"}, via=door)
    assert result.error == "ai_refused"
    if door == "rest":
        assert result.status == 422
    body = repr((result.message, result.details, result.raw.text if result.raw is not None else ""))
    assert REFUSED_TEXT not in body  # the provider's reason is never shown
    assert REFUSAL_CATEGORY not in body  # nor its category, which only the usage row and the log keep


@pytest.mark.parametrize("door", [via for via in ALL_DOORS if via != "internal"])  # internal callers get the error itself
async def test_invalid_answer_shows_no_message(client: TestClient, fake: FakeDriver, door: Via) -> None:
    secret = "the-models-own-words"
    fake.script(reply(secret), reply(secret))
    result = await client.call("read_count", {"text": "x"}, via=door)
    assert result.error == "internal_error"  # a server error that is not Busy: the generic body, on every door
    assert result.message == INTERNAL_MESSAGE
    assert secret not in repr((result.message, result.details, result.raw.text if result.raw is not None else ""))
    if door == "rest":
        assert result.status == 500
