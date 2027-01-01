"""A lock wait that times out is a clean, retryable answer (QA H3): `Busy`, REST 503 with `Retry-After`,
GraphQL code `busy`, audited as failed "Busy", and no traceback logged at error level.

The timeouts: MySQL/MariaDB 1205, PostgreSQL SQLSTATE 55P03 (lock_not_available), SQL Server 1222,
SQLite "database is locked". A `for_update(nowait=True)` that finds the row locked is answered the same way: MySQL
3572 (ER_LOCK_NOWAIT); the others give their timeout's own error."""

import logging
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from bast import Bast, Settings
from bast._context import context, system
from bast.audit import AuditEntry
from bast.auth import decode_access_token
from bast.database import DatabaseSessions
from bast.database import engine as bast_db
from bast.errors import Busy, InvalidInput
from bast.graphql import _as_graphql_error  # pyright: ignore[reportPrivateUsage]
from bast.models import registry
from bast.rest import error_response
from tests.conftest import ALL_FEATURES

APP_MODULE = "tests.apps.minishop"
PASSWORD = "correct horse battery staple"


class _Orig(Exception):
    def __init__(self, *args: Any, pgcode: str | None = None) -> None:
        super().__init__(*args)
        self.pgcode = pgcode


@pytest.mark.parametrize(
    "orig",
    [
        _Orig(1205, "Lock wait timeout exceeded; try restarting transaction"),
        _Orig(3572, "Statement aborted because lock(s) could not be acquired immediately and NOWAIT is set."),
        _Orig("lock timeout", pgcode="55P03"),
        _Orig("HYT00", "[Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Lock request time out period exceeded. (1222)"),
        _Orig("database is locked"),
    ],
    ids=["mysql", "mysql-nowait", "postgresql", "mssql", "sqlite"],
)
def test_a_lock_timeout_translates_to_busy(orig: Exception) -> None:
    assert isinstance(DatabaseSessions().translate_error(OperationalError("UPDATE t", {}, orig)), Busy)


def test_other_operational_errors_stay_untranslated() -> None:
    sessions = DatabaseSessions()
    assert sessions.translate_error(OperationalError("SELECT 1", {}, _Orig(2013, "Lost connection"))) is None
    assert isinstance(sessions.translate_error(IntegrityError("INSERT", {}, _Orig("dup"))), InvalidInput)


def test_busy_is_a_503_with_retry_after_and_a_graphql_code(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        response = error_response(Busy(), action="refresh")
        graphql = _as_graphql_error(Busy(), "refresh")
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"
    assert b'"code":"busy"' in response.body and b"try again" in response.body
    assert (graphql.extensions or {}).get("code") == "busy"
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR or r.exc_info]


@pytest.fixture
async def app(tmp_path: Path, fresh_process: None) -> AsyncIterator[tuple[Bast, str]]:
    sys.modules.pop(APP_MODULE, None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/busy.db"
    settings = Settings(database_url=url, app_key=SecretStr("busy-tests-secret-key-32-bytes-long!"), database_lock_timeout=1)
    built = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=settings)
    engine = built.database.engine
    async with engine.begin() as conn:
        await conn.run_sync(registry.metadata.create_all)
    try:
        yield built, url
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


async def test_a_request_blocked_past_the_lock_timeout_answers_503_busy(
    app: tuple[Bast, str], caplog: pytest.LogCaptureFixture
) -> None:
    built, url = app
    if url.startswith("sqlite"):
        pytest.skip("SQLite locks the whole database: the audit entry would wait on the holder too")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=built), base_url="http://test") as client:
        registered = (
            await client.post(
                "/api/auth/register",
                json={"email": "ada@example.com", "password": PASSWORD, "name": "Ada", "organization_name": "Acme"},
            )
        ).json()
        user_id = decode_access_token(registered["access_token"])
        other = create_async_engine(built.database.engine.url, poolclass=NullPool)
        try:
            async with other.connect() as holder:
                await holder.begin()
                # Refresh locks the user row: held here until rollback. SQLite locks the whole database.
                await holder.execute(text("UPDATE users SET name = 'held' WHERE id = :id"), {"id": user_id})
                with caplog.at_level(logging.WARNING):
                    reply = await client.post("/api/auth/refresh", json={"refresh_token": registered["refresh_token"]})
                await holder.rollback()
        finally:
            await other.dispose()
    assert reply.status_code == 503, reply.text
    assert reply.headers["Retry-After"] == "1"
    assert reply.json()["error"]["code"] == "busy"
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR or r.exc_info]
    async with context(actor=system("t"), org=None):
        entries = [(e.action, e.outcome, e.error) for e in await AuditEntry.query().order_by("id").get()]
    assert entries[-1] == ("refresh", "failed", "Busy")
