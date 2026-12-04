"""Refresh-token rotation is single-winner on every supported database.

Two refreshes of one token race: exactly one rotates it, the other is refused. The loser waits on the
winner's row lock (PostgreSQL, MySQL, MariaDB, SQL Server) or fails the `rowcount` guard (SQLite, which has
no row locks); either way one rotation happens. Reuse of a rotated token then signs the user out
everywhere without waiting on the row lock the refusing request still holds (InnoDB would otherwise
wait on it until the lock-wait timeout).
"""

import asyncio
from typing import Any

import pytest

from bast._context import context, system
from bast.auth import RefreshToken, decode_access_token, hash_token
from bast.auth.actions import Refresh, locked_lookup
from bast.database import Database
from bast.errors import Unauthenticated
from tests.auth.test_auth_actions import register, run

SYSTEM = system("test")


async def _refresh(token: str) -> Any:
    try:
        return await run(Refresh, {"refresh_token": token})
    except Unauthenticated as refused:
        return refused


async def test_concurrent_refresh_rotates_once(database: Database) -> None:
    first = await register()
    user_id = decode_access_token(first["access_token"])

    results = await asyncio.wait_for(
        asyncio.gather(*(_refresh(first["refresh_token"]) for _ in range(2))), timeout=20
    )

    winners = [r for r in results if isinstance(r, dict)]
    losers = [r for r in results if isinstance(r, Unauthenticated)]
    assert (len(winners), len(losers)) == (1, 1), results
    async with context(actor=SYSTEM, org=None):
        original = await RefreshToken.where(token_hash=hash_token(first["refresh_token"])).first_or_fail()
        assert original.revoked_at is not None
        stored = await RefreshToken.where(user_id=user_id).get()
    assert len(stored) == 2  # the original, and the winner's new token
    if database.engine.dialect.name != "sqlite":
        # The loser waited on the winner's row lock, then found the token revoked: the reuse path ran and
        # revoked the family, the winner's new token included. That proves the lock held (SQLite has none:
        # its loser fails the rowcount guard and the winner's new token stays valid).
        assert all(t.revoked_at is not None for t in stored)
    assert not any(isinstance(r, Exception) and not isinstance(r, Unauthenticated) for r in results)


@pytest.mark.parametrize(
    ("dialect", "clause"),
    [
        ("postgresql", "FOR UPDATE"),
        ("mysql", "FOR UPDATE"),
        ("mariadb", "FOR UPDATE"),
        ("mssql", "WITH (UPDLOCK, ROWLOCK)"),
    ],
)
def test_token_lookup_locks_the_row_on_every_dialect(dialect: str, clause: str) -> None:
    """The lookup `Refresh` rotates under renders a row lock natively on each server database (SQLite has
    none: its `rowcount` guard and single writer keep rotation single-winner)."""
    from sqlalchemy.dialects import mssql, mysql, postgresql

    target = {"postgresql": postgresql, "mysql": mysql, "mariadb": mysql, "mssql": mssql}[dialect].dialect()
    assert clause in str(locked_lookup(RefreshToken, "x").compile(dialect=target))


def test_row_lock_statement_lives_in_the_dialect_helper() -> None:
    from bast.database.dialect import for_update

    assert for_update.__module__ == "bast.database.dialect"
