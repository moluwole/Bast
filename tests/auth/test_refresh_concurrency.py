"""Refresh-token rotation is single-winner on every supported database.

Two refreshes of one token race: exactly one rotates it, the other is refused. The loser waits on the
winner's row lock (PostgreSQL, MySQL, MariaDB, SQL Server) or fails the `rowcount` guard (SQLite, which has
no row locks); either way one rotation happens. Reuse of a rotated token then signs the user out
everywhere without waiting on the row lock the refusing request still holds (InnoDB would otherwise
wait on it until the lock-wait timeout).
"""

import asyncio
import time
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import event

from bast._context import Context, context, system
from bast.auth import RefreshToken, decode_access_token, hash_token
from bast.auth import actions as auth_actions
from bast.auth.actions import Logout, Refresh, locked_lookup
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


class Statements:
    """When the statements this test cares about were sent and when they came back (per engine).

    `sent` is set once `wanted` statements matching `matches` have gone to the database: the explicit
    sync point the races below wait on, instead of a fixed sleep."""

    def __init__(self, database: Database, matches: Callable[[str], bool], wanted: int) -> None:
        self.matches = matches
        self.wanted = wanted
        self.sent = asyncio.Event()
        self.done = asyncio.Event()
        self.started: list[str] = []
        self.finished: list[tuple[str, float]] = []
        self.engine = database.engine.sync_engine

    def __enter__(self) -> "Statements":
        event.listen(self.engine, "before_cursor_execute", self._before)
        event.listen(self.engine, "after_cursor_execute", self._after)
        return self

    def __exit__(self, *exc: object) -> None:
        event.remove(self.engine, "before_cursor_execute", self._before)
        event.remove(self.engine, "after_cursor_execute", self._after)

    def _task(self) -> str:
        task = asyncio.current_task()
        return task.get_name() if task is not None else "?"

    def _before(self, conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        if self.matches(statement):
            self.started.append(self._task())
            if len(self.started) >= self.wanted:
                self.sent.set()

    def _after(self, conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        if self.matches(statement):
            self.finished.append((self._task(), time.monotonic()))
            if len(self.finished) >= self.wanted:
                self.done.set()

    async def wait_until_sent(self) -> None:
        """Wait for the statements, then a moment for the database to receive them and queue on the lock."""
        try:
            await asyncio.wait_for(self.sent.wait(), timeout=10)
        except TimeoutError:
            raise AssertionError(f"the interleaving did not happen: sent {self.started}") from None
        await asyncio.sleep(0.1)


def _locked_token_read(statement: str) -> bool:
    """The locking read of `locked_by_hash` (by id and hash): the statement both refreshes queue on."""
    flat = " ".join(statement.split())
    return flat.startswith("SELECT") and "FROM refresh_tokens" in flat and "refresh_tokens.id =" in flat


def _token_sorting_before(token_hash: str) -> str:
    return next(p for p in (f"sorts-first-{i}" for i in range(10_000)) if hash_token(p) < token_hash)


async def test_concurrent_refresh_survives_a_new_token_that_sorts_before_the_old_one(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The winner's new token lands in the index gap just before the token both requests lock, while
    the loser is already queued for that lock (the interleaving CI hit by chance on MariaDB).

    Locking through the unique `token_hash` index left a next-key lock (record plus the gap before it)
    on MariaDB: the winner's insert into that gap then waited on the loser's queued request, and the
    loser on the winner's lock, a deadlock (1213). One request must still win, the other be refused."""
    first = await register()
    plaintext = _token_sorting_before(hash_token(first["refresh_token"]))
    monkeypatch.setattr(auth_actions, "new_opaque_token", lambda: (plaintext, hash_token(plaintext)))
    issue = auth_actions._issue_tokens  # pyright: ignore[reportPrivateUsage]
    issued: list[float] = []

    with Statements(database, _locked_token_read, wanted=2) as reads:

        async def issue_after_the_loser_queues(user_id: int, **options: Any) -> dict[str, Any]:
            await reads.wait_until_sent()  # the winner holds the lock; the loser's locking read is queued on it
            tokens = await issue(user_id, **options)
            issued.append(time.monotonic())
            return tokens

        monkeypatch.setattr(auth_actions, "_issue_tokens", issue_after_the_loser_queues)
        results = await asyncio.wait_for(
            asyncio.gather(*(asyncio.create_task(_refresh(first["refresh_token"]), name=f"refresh-{i}") for i in range(2))),
            timeout=20,
        )

    assert not any(isinstance(r, Exception) and not isinstance(r, Unauthenticated) for r in results), results
    winners = [r for r in results if isinstance(r, dict)]
    assert len(winners) == 1, results
    assert winners[0]["refresh_token"] == plaintext
    if database.engine.dialect.name != "sqlite":  # row locks: the loser's read waited past the insert
        assert len(reads.finished) == 2 and reads.finished[-1][1] > issued[0], (reads.finished, issued)


async def _logout(token: str) -> Any:
    return await run(Logout, {"refresh_token": token})


async def test_logout_racing_a_refresh_does_not_deadlock(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """Logout of the token a refresh is rotating, with the refresh's new token sorting just before it.

    Logout's `UPDATE ... WHERE token_hash = ...` locked through the unique index (on MariaDB a next-key
    lock: the record and the gap before it), then queued on the refresh's row lock; the refresh's insert
    into that gap then waited on Logout: a deadlock. Both must finish: one rotation, the old token revoked."""
    first = await register()
    plaintext = _token_sorting_before(hash_token(first["refresh_token"]))
    monkeypatch.setattr(auth_actions, "new_opaque_token", lambda: (plaintext, hash_token(plaintext)))
    issue = auth_actions._issue_tokens  # pyright: ignore[reportPrivateUsage]

    def logout_write(statement: str) -> bool:
        task = asyncio.current_task()
        return statement.lstrip().startswith("UPDATE refresh_tokens") and task is not None and task.get_name() == "logout"

    with Statements(database, _locked_token_read, wanted=1) as reads, Statements(database, logout_write, wanted=1) as writes:

        async def issue_after_logout_queues(user_id: int, **options: Any) -> dict[str, Any]:
            await writes.wait_until_sent()  # Logout's write is queued on the refresh's row lock
            return await issue(user_id, **options)

        monkeypatch.setattr(auth_actions, "_issue_tokens", issue_after_logout_queues)
        refreshing = asyncio.create_task(_refresh(first["refresh_token"]), name="refresh")
        await asyncio.wait_for(reads.done.wait(), timeout=10)  # the refresh holds its row lock
        logging_out = asyncio.create_task(_logout(first["refresh_token"]), name="logout")
        results = await asyncio.wait_for(asyncio.gather(refreshing, logging_out, return_exceptions=True), timeout=20)

    assert not any(isinstance(r, BaseException) and not isinstance(r, Unauthenticated) for r in results), results
    async with context(actor=SYSTEM, org=None):
        original = await RefreshToken.where(token_hash=hash_token(first["refresh_token"])).first_or_fail()
    assert original.revoked_at is not None
    assert results[1] == {"ok": True}


async def test_reuse_detection_releases_its_row_lock_before_revoking_the_family(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request never waits on its own lock. The family is revoked in a transaction of its own (so it
    survives the refusal); the refusing action's transaction, which holds the presented token's row
    lock, must have ended first. SQL Server's UPDATE scans and U-locks the rows it reads, the locked
    one included, so it waited forever on the lock its own request still held."""
    first = await register()
    assert await _refresh(first["refresh_token"])  # rotates: the token is now revoked
    locked = auth_actions.locked_by_hash
    revoke = auth_actions._revoke_refresh_tokens  # pyright: ignore[reportPrivateUsage]
    action_contexts: list[Context] = []
    open_transactions: list[bool] = []

    async def locked_and_remembered(ctx: Context, model: Any, token_hash: str) -> Any:
        action_contexts.append(ctx)
        return await locked(ctx, model, token_hash)

    async def revoke_and_record(own: Context, user_id: int) -> None:
        assert own is not action_contexts[-1]  # a context of its own
        open_transactions.append(action_contexts[-1].session.in_transaction())
        await revoke(own, user_id)

    monkeypatch.setattr(auth_actions, "locked_by_hash", locked_and_remembered)
    monkeypatch.setattr(auth_actions, "_revoke_refresh_tokens", revoke_and_record)

    assert isinstance(await _refresh(first["refresh_token"]), Unauthenticated)
    assert open_transactions == [False]
    async with context(actor=SYSTEM, org=None):
        stored = await RefreshToken.where(user_id=decode_access_token(first["access_token"])).get()
    assert len(stored) == 2 and all(t.revoked_at is not None for t in stored)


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
    assert clause in str(locked_lookup(RefreshToken, 1, "x").compile(dialect=target))


def test_row_lock_statement_lives_in_the_dialect_helper() -> None:
    from bast.database.dialect import for_update

    assert for_update.__module__ == "bast.database.dialect"
