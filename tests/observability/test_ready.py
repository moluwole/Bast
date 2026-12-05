"""`GET /ready`: 200 or 503 with a fixed body, the same for every failure; what failed goes to the log by class
name only (never a message, which can carry a connection URL)."""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError
from starlette.requests import Request
from starlette.routing import Route

from bast import Bast
from bast.jobs.drivers.memory import MemoryDriver
from bast.jobs.runtime import runtime
from bast.settings import Settings

pytestmark = pytest.mark.usefixtures("fresh_process")  # each test builds apps: no models left from other tests

SECRET_URL = "redis://:s3cret@h/0"
UNAVAILABLE = {"status": "unavailable"}


async def get_ready(app: Bast) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get("/ready")


def sqlite(tmp_path: Path, **extra: Any) -> Settings:
    return Settings(database_url=f"sqlite+aiosqlite:///{tmp_path}/ready.db", queue_driver="memory", **extra)


@pytest.fixture
async def with_database(tmp_path: Path) -> AsyncIterator[Bast]:
    app = Bast(features=["observability", "database"], settings=sqlite(tmp_path))
    try:
        yield app
    finally:
        await app.database.engine.dispose()


@pytest.fixture
async def with_redis() -> Bast:
    # Built (no connection is made) with the Redis driver: the check exists; each test sets what `ping` does.
    return Bast(
        features=["observability", "jobs"],
        settings=Settings(queue_driver="redis", redis_url=SecretStr(SECRET_URL)),
    )


class Engine:
    """Stands in for the database's engine (a real one refuses to have `connect` replaced)."""

    def __init__(self, connect: Callable[[], Any]) -> None:
        self.connect = connect

    async def dispose(self) -> None:
        return None


def database_fails(app: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    def connect() -> None:
        raise OperationalError("SELECT 1", {}, Exception("could not connect to postgresql://u:s3cret@h/db"))

    monkeypatch.setattr(app.database, "engine", Engine(connect))


def redis_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    async def ping() -> None:
        raise ConnectionError(SECRET_URL)

    monkeypatch.setattr(runtime().driver, "ping", ping)


def headers_of(response: httpx.Response) -> dict[str, str]:
    varies = ("date", "x-request-id")  # the request id differs per request
    return {name: value for name, value in response.headers.items() if name not in varies}


async def test_ready_without_checks(tmp_path: Path) -> None:
    response = await get_ready(Bast(features=["observability"], settings=sqlite(tmp_path)))
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}
    assert response.headers["cache-control"] == "no-store"


async def test_ready_database_up(with_database: Bast) -> None:
    response = await get_ready(with_database)
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}
    assert response.headers["cache-control"] == "no-store"


async def test_ready_database_down(
    with_database: Bast, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    database_fails(with_database, monkeypatch)
    with caplog.at_level(logging.DEBUG):
        response = await get_ready(with_database)
    assert response.status_code == 503
    assert response.json() == UNAVAILABLE
    assert response.headers["cache-control"] == "no-store"
    assert "s3cret" not in response.text
    records = [r for r in caplog.records if r.name == "bast.health"]
    assert len(records) == 1 and records[0].levelno == logging.WARNING
    assert "database" in records[0].getMessage() and "OperationalError" in records[0].getMessage()
    assert all("s3cret" not in r.getMessage() and r.exc_info is None for r in caplog.records)
    assert "s3cret" not in caplog.text


async def test_ready_unopenable_database(tmp_path: Path) -> None:
    settings = Settings(database_url=f"sqlite+aiosqlite:///{tmp_path}/missing/dir/x.db", queue_driver="memory")
    app = Bast(features=["observability", "database"], settings=settings)
    try:
        response = await get_ready(app)
    finally:
        await app.database.engine.dispose()
    assert response.status_code == 503
    assert response.json() == UNAVAILABLE


async def test_ready_redis_down(
    with_redis: Bast, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    redis_fails(monkeypatch)
    with caplog.at_level(logging.DEBUG):
        response = await get_ready(with_redis)
    assert response.status_code == 503
    assert response.json() == UNAVAILABLE
    assert "s3cret" not in response.text
    records = [r for r in caplog.records if r.name == "bast.health"]
    assert len(records) == 1
    assert "redis" in records[0].getMessage() and "ConnectionError" in records[0].getMessage()
    assert "s3cret" not in caplog.text and all(r.exc_info is None for r in caplog.records)


async def test_cancellation_of_a_check_propagates_and_is_not_logged_as_a_failure(
    with_redis: Bast, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def ping() -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(runtime().driver, "ping", ping)
    route = next(r for r in with_redis.routes if isinstance(r, Route) and r.path == "/ready")
    request = Request({"type": "http", "method": "GET", "path": "/ready", "headers": [], "query_string": b""})
    with caplog.at_level(logging.DEBUG), pytest.raises(asyncio.CancelledError):
        await route.endpoint(request)
    assert [r for r in caplog.records if r.name == "bast.health"] == []


async def test_ready_redis_up(with_redis: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    async def ping() -> None:
        return None

    monkeypatch.setattr(runtime().driver, "ping", ping)
    assert (await get_ready(with_redis)).status_code == 200


async def test_no_redis_check_with_the_memory_driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = Bast(features=["observability", "jobs"], settings=sqlite(tmp_path))

    async def ping() -> None:
        raise ConnectionError("never called")

    monkeypatch.setattr(runtime().driver, "ping", ping)
    assert (await get_ready(app)).status_code == 200


async def test_ready_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app = Bast(features=["observability", "database"], settings=sqlite(tmp_path, ready_timeout=0.1))

    class Slow:
        async def __aenter__(self) -> None:
            await asyncio.sleep(10)

        async def __aexit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(app.database, "engine", Engine(Slow))
    started = time.monotonic()
    with caplog.at_level(logging.DEBUG):
        response = await get_ready(app)
    await app.database.engine.dispose()
    assert time.monotonic() - started < 1
    assert response.status_code == 503
    assert response.json() == UNAVAILABLE
    assert "TimeoutError" in caplog.text


async def test_same_body_for_every_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_app = Bast(features=["observability", "database"], settings=sqlite(tmp_path))
    database_fails(db_app, monkeypatch)
    database_down = await get_ready(db_app)
    await db_app.database.engine.dispose()

    redis_app = Bast(
        features=["observability", "jobs"],
        settings=Settings(queue_driver="redis", redis_url=SecretStr(SECRET_URL)),
    )
    redis_fails(monkeypatch)
    redis_down = await get_ready(redis_app)

    assert database_down.status_code == redis_down.status_code == 503
    assert database_down.content == redis_down.content
    assert headers_of(database_down) == headers_of(redis_down)


async def test_ready_absent_without_feature(tmp_path: Path) -> None:
    app = Bast(features=[], settings=sqlite(tmp_path))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/ready")).status_code == 404
        health = await client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}


async def test_memory_driver_ping() -> None:
    driver = MemoryDriver(status_retention=60, visibility_margin=30)
    assert await driver.ping() is None


class CountingEngine(Engine):
    """An engine whose connection takes `delay` seconds to open and counts the checks that ran."""

    def __init__(self, delay: float, *, fail: bool = False) -> None:
        self.runs = 0
        self.delay = delay
        self.fail = fail
        super().__init__(self._connect)

    def _connect(self) -> Any:
        engine = self

        class Connection:
            async def __aenter__(self) -> Any:
                engine.runs += 1
                await asyncio.sleep(engine.delay)
                if engine.fail:
                    raise OperationalError("SELECT 1", {}, Exception("down"))
                return self

            async def __aexit__(self, *exc: object) -> None:
                return None

            async def execute(self, *args: object) -> None:
                return None

        return Connection()


async def test_concurrent_requests_share_one_run_of_the_checks(
    with_database: Bast, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    engine = CountingEngine(0.2, fail=True)
    monkeypatch.setattr(with_database.database, "engine", engine)
    with caplog.at_level(logging.DEBUG):
        responses = await asyncio.gather(*(get_ready(with_database) for _ in range(8)))
    assert engine.runs == 1
    assert {r.status_code for r in responses} == {503}
    assert [r.json() for r in responses] == [UNAVAILABLE] * 8
    assert len([r for r in caplog.records if r.name == "bast.health"]) == 1  # one warning per run, not per waiter


async def test_nothing_is_cached_once_the_run_has_finished(with_database: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = CountingEngine(0.01)
    monkeypatch.setattr(with_database.database, "engine", engine)
    assert (await get_ready(with_database)).status_code == 200
    assert (await get_ready(with_database)).status_code == 200
    assert engine.runs == 2


async def test_a_cancelled_waiter_does_not_cancel_the_shared_run(
    with_database: Bast, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = CountingEngine(0.2)
    monkeypatch.setattr(with_database.database, "engine", engine)
    first = asyncio.create_task(get_ready(with_database))
    await asyncio.sleep(0.05)  # the first request is running the checks
    second = asyncio.create_task(get_ready(with_database))
    await asyncio.sleep(0.05)
    first.cancel()  # the runner of the shared checks goes away
    response = await second
    assert response.status_code == 200
    assert engine.runs == 1
