"""The `bast.db.pool.connections` gauge: one point per pool state, read when the metrics are collected; nothing
for a pool that cannot say (SQLite's default) or an app with no database yet, and never an error."""

from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import AsyncAdaptedQueuePool

from bast import Bast
from bast.database.engine import create_engine
from bast.errors import ConfigurationError
from bast.observability.pool import register_pool_gauge
from bast.settings import Settings
from tests.observability.conftest import Telemetry

pytestmark = pytest.mark.usefixtures("fresh_process")

GAUGE = "bast.db.pool.connections"


class Current:
    """The engine the gauge under test reads. The gauge callbacks of earlier tests stay registered on the global
    meter for the process; `retire` makes this test's one report nothing afterwards."""

    def __init__(self, engine: AsyncEngine | None) -> None:
        self.engine = engine

    def __call__(self) -> AsyncEngine | None:
        return self.engine

    def retire(self) -> None:
        self.engine = None


def states(otel: Telemetry) -> dict[str, int]:
    """The latest gauge points by state; the points of retired gauges are absent (they report nothing)."""
    return {point.attributes["bast.db.pool.state"]: point.value for point in otel.metrics().get(GAUGE, [])}


@pytest.fixture
async def current(otel: Telemetry) -> AsyncIterator[Current]:
    holder = Current(None)
    yield holder
    holder.retire()


@pytest.fixture
def app_gauge_reset() -> Iterator[None]:
    """The reader an app registers stays registered for the process: leave the gauge reading nothing afterwards."""
    yield
    register_pool_gauge(lambda: None)


def sqlite_url(tmp_path: Path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path}/pool.db"


async def test_pool_gauge_counts(otel: Telemetry, current: Current, tmp_path: Path) -> None:
    engine = create_engine(sqlite_url(tmp_path), poolclass=AsyncAdaptedQueuePool, pool_size=2, max_overflow=1)
    current.engine = engine
    register_pool_gauge(current)
    try:
        async with engine.connect():
            assert states(otel) == {"in_use": 1, "idle": 0, "overflow": 0}
            async with engine.connect(), engine.connect():
                assert states(otel)["in_use"] == 3
                assert states(otel)["overflow"] == 1
        assert states(otel) == {"in_use": 0, "idle": 2, "overflow": 0}
    finally:
        await engine.dispose()


async def test_pool_gauge_silent_for_sqlite_default_pool(otel: Telemetry, current: Current) -> None:
    """An in-memory SQLite database's pool (a static one) has no checkout counts. (A file database gets a queue
    pool since SQLAlchemy 2.0, which has them and is reported like any other.)"""
    engine = create_engine("sqlite+aiosqlite://")
    current.engine = engine
    register_pool_gauge(current)
    try:
        async with engine.connect():
            assert states(otel) == {}
    finally:
        await engine.dispose()


async def test_pool_gauge_silent_without_an_engine(otel: Telemetry, current: Current) -> None:
    register_pool_gauge(current)
    assert states(otel) == {}


async def test_pool_gauge_never_raises(otel: Telemetry, current: Current) -> None:
    def broken() -> AsyncEngine | None:
        raise RuntimeError("boom")

    register_pool_gauge(broken)
    assert states(otel) == {}


@pytest.mark.usefixtures("app_gauge_reset")
async def test_app_gauge_reads_the_engine_installed_after_it(otel: Telemetry, tmp_path: Path) -> None:
    """`observability` installs before `database`: the gauge finds the engine only once it exists."""
    settings = Settings(database_url=sqlite_url(tmp_path), queue_driver="memory")
    app = Bast(features=["observability", "database"], settings=settings)
    original = app.database.engine
    engine = create_engine(sqlite_url(tmp_path), poolclass=AsyncAdaptedQueuePool, pool_size=2)
    app.database.engine = engine
    try:
        async with engine.connect():
            assert states(otel)["in_use"] == 1
    finally:
        app.database.engine = original
        await engine.dispose()
        await original.dispose()


async def test_app_without_database_reports_nothing(otel: Telemetry, current: Current) -> None:
    register_pool_gauge(current)  # nothing to read: building an app without `database` must not change that
    Bast(features=["observability"], settings=Settings(queue_driver="memory"))
    assert states(otel) == {}


@pytest.mark.usefixtures("app_gauge_reset")
async def test_app_reader_returns_nothing_before_the_database_is_set(otel: Telemetry, tmp_path: Path) -> None:
    """The reader the module registers meets an app whose `database` raises ConfigurationError: no points, no error."""
    settings = Settings(database_url=sqlite_url(tmp_path), queue_driver="memory")
    app = Bast(features=["observability", "database"], settings=settings)
    await app.database.engine.dispose()
    app_state: Any = app  # no public way to unset the database (its setter takes a Database): clear the private slot
    app_state._database = None
    with pytest.raises(ConfigurationError):
        app.database  # noqa: B018
    assert states(otel) == {}
