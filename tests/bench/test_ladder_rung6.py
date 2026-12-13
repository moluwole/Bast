"""Ladder rung 6, Bast side: approving an order queues one `NotifyCustomer` job, run by a worker as
the manager who approved, with its own audit row."""

import importlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from bast import Settings
from bast.database import engine as bast_db
from bast.jobs import run_pending
from bast.models import registry
from bench.ladder import bast_app, celery_app, common, fastapi_app
from bench.ladder.seed import seed

APP_KEY = "ladder-parity-secret-key-at-least-32-bytes"
DENIED_ROW = (
    "notify_customer", "denied", "CallerDenied", "user", str(common.MANAGER_ID), "job", 1, common.LIST_ORG,
    {"order_id": 1},
)
"""The job's audit row once the manager who approved order 1 has left the organization."""


@pytest.fixture
async def rung6(tmp_path: Path, fresh_process: None) -> AsyncIterator[tuple[str, dict[str, str], httpx.AsyncClient]]:
    url = f"sqlite+aiosqlite:///{tmp_path}/rung6.db"
    settings = Settings(database_url=url, app_key=SecretStr(APP_KEY), queue_driver="memory")
    app = bast_app.create_app(6, settings)
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        info = await seed(url, 6, app_key=APP_KEY, list_orders=30, approve_orders=10)
        tokens = {k.removesuffix("_token"): v for k, v in info.items() if k.endswith("_token")}
        common.EVENTS.reset()
        common.NOTIFIED.reset()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield url, tokens, client
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


async def audit_rows(url: str) -> list[tuple[Any, ...]]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT action, outcome, error, actor_type, actor_id, via, record_id, organization_id, inputs "
                    "FROM bast_audit_entries ORDER BY id"
                )
            )
            return [(*row[:8], json.loads(row[8]) if isinstance(row[8], str) else row[8]) for row in rows]
    finally:
        await engine.dispose()


def test_rung_six_is_the_jobs_rung() -> None:
    assert common.RUNGS == (1, 2, 3, 4, 5, 6, 7)
    assert common.FEATURES[6] == ("database", "auth", "organizations", "audit", "jobs")
    assert [rung for rung in common.RUNGS if "jobs" in common.FEATURES[rung]] == [6]  # rung 7 branches off rung 5
    assert common.FEATURES[7] == (*common.FEATURES[5], "views")


async def test_bast_rung6_queues_one_job_per_approve(rung6: tuple[str, dict[str, str], httpx.AsyncClient]) -> None:
    url, tokens, client = rung6
    headers = {"Authorization": f"Bearer {tokens['manager']}", "X-Organization": str(common.LIST_ORG)}
    response = await client.post("/api/orders/1/approve", headers=headers)
    assert response.status_code == 200
    assert common.NOTIFIED.count == 0
    assert await run_pending() == 1
    assert (common.NOTIFIED.count, list(common.NOTIFIED.recent)) == (1, [1])
    assert await audit_rows(url) == [
        ("approve_order", "succeeded", None, "user", str(common.MANAGER_ID), "rest", 1, common.LIST_ORG, {"order_id": 1}),
        (
            common.NOTIFY_ACTION, "succeeded", None, "user", str(common.MANAGER_ID), "job", 1, common.LIST_ORG,
            {"order_id": 1},
        ),
    ]


async def test_a_denied_approve_queues_nothing(rung6: tuple[str, dict[str, str], httpx.AsyncClient]) -> None:
    _, tokens, client = rung6
    headers = {"Authorization": f"Bearer {tokens['clerk']}", "X-Organization": str(common.LIST_ORG)}
    response = await client.post("/api/orders/1/approve", headers=headers)
    assert response.status_code == 403
    assert await run_pending() == 0
    assert common.NOTIFIED.count == 0


async def test_the_job_is_denied_when_the_manager_lost_the_role(
    rung6: tuple[str, dict[str, str], httpx.AsyncClient],
) -> None:
    url, tokens, client = rung6
    headers = {"Authorization": f"Bearer {tokens['manager']}", "X-Organization": str(common.LIST_ORG)}
    assert (await client.post("/api/orders/1/approve", headers=headers)).status_code == 200
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM memberships WHERE user_id = :u AND organization_id = :o"),
                {"u": common.MANAGER_ID, "o": common.LIST_ORG},
            )
    finally:
        await engine.dispose()
    assert await run_pending() == 1
    assert common.NOTIFIED.count == 0
    rows = await audit_rows(url)
    assert rows[1:] == [DENIED_ROW]


# --- the FastAPI twin's Celery app ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "sync"),
    [
        ("postgresql+asyncpg://u:p@db:5432/ladder", "postgresql+psycopg2://u:p@db:5432/ladder"),
        ("sqlite+aiosqlite:////tmp/ladder.db", "sqlite:////tmp/ladder.db"),
        ("postgresql+psycopg2://u:p@db/ladder", "postgresql+psycopg2://u:p@db/ladder"),
        ("mysql+asyncmy://u:p@db/ladder", "mysql+asyncmy://u:p@db/ladder"),
    ],
)
def test_sync_url(url: str, sync: str) -> None:
    assert celery_app.sync_url(url) == sync


def test_the_celery_app_is_configured_as_bast_s_queue() -> None:
    app = celery_app.make_celery("redis://redis:6379/0", "sqlite:///unused.db")
    conf = app.conf
    assert (conf.broker_url, conf.result_backend) == ("redis://redis:6379/0", "redis://redis:6379/0")
    assert (conf.task_serializer, conf.result_serializer, conf.accept_content) == ("json", "json", ["json"])
    assert (conf.task_acks_late, conf.task_track_started, conf.result_expires) == (True, True, 7 * 24 * 3600)
    task = app.tasks[celery_app.NOTIFY_TASK]
    assert task.autoretry_for == (Exception,)
    assert (task.max_retries, task.retry_backoff, task.retry_backoff_max, task.retry_jitter) == (3, 5, 3600, False)


def test_importing_the_celery_module_needs_no_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    importlib.reload(celery_app)
    with pytest.raises(KeyError):
        _ = celery_app.celery  # built from the environment only when the worker asks for it


def test_the_worker_app_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@db/ladder")
    importlib.reload(celery_app)
    app = celery_app.celery
    assert app is celery_app.celery  # built once
    assert app.conf.broker_url == "redis://redis:6379/0"
    assert celery_app.notify_customer is app.tasks[celery_app.NOTIFY_TASK]


def test_each_celery_app_runs_its_own_task(tmp_path: Path) -> None:
    """Two apps in one process (the tests build one per database): each one's task writes its own database."""
    first = celery_app.make_celery("redis://127.0.0.1:1/0", f"sqlite:///{tmp_path}/first.db")
    second = celery_app.make_celery("redis://127.0.0.1:1/0", f"sqlite:///{tmp_path}/second.db")
    run_first, run_second = first.tasks[celery_app.NOTIFY_TASK], second.tasks[celery_app.NOTIFY_TASK]
    # Celery's default `shared=True` would hand every app built later the first app's function.
    assert run_first.__wrapped__ is not run_second.__wrapped__


def test_rung_six_without_enqueue_queues_through_the_celery_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`create_app(6)` with no `enqueue` (the benchmark's path) wires the task's `delay` on REDIS_URL; no Redis is contacted."""
    built: list[tuple[str, str]] = []
    real_make_celery = celery_app.make_celery

    def recording_make_celery(redis_url: str, database_url: str) -> Any:
        built.append((redis_url, database_url))
        return real_make_celery(redis_url, database_url)

    monkeypatch.setattr(celery_app, "make_celery", recording_make_celery)
    url = f"sqlite+aiosqlite:///{tmp_path}/wiring.db"
    app = fastapi_app.create_app(6, database_url=url, app_key=APP_KEY, redis_url="redis://127.0.0.1:1/0")
    assert built == [("redis://127.0.0.1:1/0", url)]
    enqueue: Any = app.state.enqueue
    task = enqueue.__self__
    assert enqueue.__func__ is type(task).delay
    assert task.name == celery_app.NOTIFY_TASK
    assert task.app.conf.broker_url == "redis://127.0.0.1:1/0"
