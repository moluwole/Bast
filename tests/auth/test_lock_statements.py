"""The statements sign-out and refresh lock with (Cody N-6): the live ids are read in id order, so two
revocations lock rows in the same order; on PostgreSQL the user row is locked FOR NO KEY UPDATE, which
does not block a concurrent insert of a row referencing the user (a foreign key takes FOR KEY SHARE)."""

from typing import Any

import pytest
from sqlalchemy import event

from bast.auth.actions import Refresh
from bast.database import Database
from bast.errors import Unauthenticated
from tests.auth.test_auth_actions import register, run


async def test_reuse_detection_reads_ids_in_order_and_locks_the_user_as_the_dialect_allows(database: Database) -> None:
    first = await register()
    await run(Refresh, {"refresh_token": first["refresh_token"]})
    seen: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        seen.append(" ".join(statement.split()))

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        with pytest.raises(Unauthenticated):
            await run(Refresh, {"refresh_token": first["refresh_token"]})  # reuse: the sign-out follow-up runs
    finally:
        event.remove(engine, "before_cursor_execute", record)
    [ids] = [s for s in seen if s.startswith("SELECT refresh_tokens.id") and "revoked_at IS NULL" in s]
    assert "ORDER BY refresh_tokens.id" in ids
    user_locks = [s for s in seen if s.startswith("SELECT") and "FROM users" in s]
    assert len(user_locks) == 2  # the reuse check, then the sign-out
    expected = {
        "postgresql": "FOR NO KEY UPDATE",
        "mysql": "FOR UPDATE",
        "mariadb": "FOR UPDATE",
        "mssql": "WITH (UPDLOCK, ROWLOCK)",
    }.get(database.engine.dialect.name)
    if expected is not None:
        assert all(expected in lock for lock in user_locks), user_locks
