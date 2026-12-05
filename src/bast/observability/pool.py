"""The database connection-pool gauge: `bast.db.pool.connections`, one point per pool state, read when the metrics
are collected.

The states are `in_use` (checked out), `idle` (checked in) and `overflow` (connections beyond the pool size, never
negative), under the attribute `bast.db.pool.state`. A pool that cannot say (SQLite's default one) gives no points,
and the callback never raises: a metrics read must not fail the app or the exporter."""

from collections.abc import Callable, Iterable
from typing import Any

from opentelemetry.metrics import CallbackOptions, Observation
from sqlalchemy.ext.asyncio import AsyncEngine

from bast.observability.telemetry import meter

STATE = "bast.db.pool.state"
"""The attribute naming which pool state a point counts."""


def _no_engine() -> AsyncEngine | None:
    return None


_engine_of: Callable[[], AsyncEngine | None] = _no_engine
"""Where the gauge finds the engine: the latest `register_pool_gauge` call's."""


def _observations() -> Iterable[Observation]:
    engine = _engine_of()
    if engine is None:
        return []
    pool: Any = engine.sync_engine.pool
    in_use, idle, overflow = pool.checkedout(), pool.checkedin(), pool.overflow()
    return [
        Observation(in_use, {STATE: "in_use"}),
        Observation(idle, {STATE: "idle"}),
        Observation(max(overflow, 0), {STATE: "overflow"}),
    ]


def _callback(options: CallbackOptions) -> Iterable[Observation]:
    try:
        return _observations()
    except Exception:  # noqa: BLE001  (a pool without these methods, a disposed engine: report nothing)
        return []


def register_pool_gauge(engine_of: Callable[[], AsyncEngine | None]) -> None:
    """Register the pool gauge; each collection asks `engine_of` for the engine to read.

    The engine is asked for lazily because the `observability` feature installs before `database`: when the gauge
    is registered the app has no engine yet, and the gauge reports nothing until it does.

    A process has one gauge: the SDK keeps the first registration of an instrument name and drops the callbacks of
    later ones, so the callback is shared and the latest `engine_of` is the one it reads (one app per process)."""
    global _engine_of
    _engine_of = engine_of
    meter().create_observable_gauge(
        "bast.db.pool.connections",
        callbacks=[_callback],
        unit="{connection}",
        description="Database pool connections by state",
    )
