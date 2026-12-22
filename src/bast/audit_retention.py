"""Pruning the audit log (`bast_audit_entries`) and the change log (`bast_changes`) of entries older than a cut-off,
for `panther audit:prune` (17tnw2bvnj4).

Nothing calls these on its own: the retention settings (`AUDIT_RETENTION_DAYS`, `CHANGE_LOG_RETENTION_DAYS`) are only
the command's default cut-off, and an entry is deleted only when the command runs. It runs on `DATABASE_URL`, which
should name the role that owns the tables: the app's own role keeps `INSERT` and `SELECT` only.

Both tables are pruned by primary key. The largest id older than the cut-off is found once (ids rise with inserts),
then ranges of `batch` ids up to it are deleted, each range in its own transaction, so no statement scans the table
by `created_at` more than once and no transaction runs long. For the change log each range's transaction drops the
append-only triggers (`bast.change_log.APPEND_ONLY`), deletes, and recreates them with Bast's own statements: an
app's write waits for one batch at most, and the triggers are back after every commit. PostgreSQL, SQLite and SQL
Server roll the drop back with a failed batch (on SQLite the batch opens its transaction with `BEGIN` before the drop,
since Python's driver would otherwise run the drop on its own). MySQL and MariaDB commit DDL as it runs, so there the table is unguarded
while each batch runs: the caller must accept that (`confirm_unguarded`), and a failed batch recreates the triggers.

A prune that deleted leaves one audit entry of its own (`audit.prune`, the system actor `audit-prune`).
"""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection

from bast._context import system
from bast._dialects import MYSQL_FAMILY
from bast.audit import AuditEntry
from bast.change_log import APPEND_ONLY, ChangeEntry
from bast.database.engine import get_database
from bast.hooks import audit_record, get_hooks
from bast.models.table_schema import Statements

BATCH: Final = 10_000
"""Ids per batch (each its own transaction)."""
ACTOR: Final = system("audit-prune")
ACTION: Final = "audit.prune"


@dataclass(frozen=True)
class Pruned:
    """What one prune did (or, for a dry run, would do)."""

    table: str
    cutoff: datetime
    deleted: int


class PruneRefused(Exception):
    """The prune cannot run as asked (the message says why and what to pass)."""


def _dialect() -> str:
    return get_database().engine.dialect.name


def _cutoff(older_than_days: int, now: datetime | None) -> datetime:
    if older_than_days < 1:
        raise ValueError("A prune keeps at least 1 day: older_than_days must be at least 1")
    return (now or datetime.now(UTC)) - timedelta(days=older_than_days)


async def _bounds(table: sa.Table, cutoff: datetime) -> tuple[int | None, int | None]:
    """The smallest id, and the largest id of an entry created before `cutoff` (None, None: nothing to prune)."""
    async with get_database().engine.connect() as conn:
        last = (await conn.execute(sa.select(sa.func.max(table.c.id)).where(table.c.created_at < cutoff))).scalar()
        if last is None:
            return None, None
        first = (await conn.execute(sa.select(sa.func.min(table.c.id)))).scalar()
    return first, last


async def _count(table: sa.Table, last: int) -> int:
    async with get_database().engine.connect() as conn:
        return int((await conn.execute(sa.select(sa.func.count()).select_from(table).where(table.c.id <= last))).scalar() or 0)


async def _delete_range(conn: AsyncConnection, table: sa.Table, start: int, stop: int, last: int) -> int:
    """Delete the ids in `[start, stop)` that are at most `last`; how many went."""
    result = await conn.execute(table.delete().where(table.c.id >= start, table.c.id < stop, table.c.id <= last))
    return result.rowcount


def _statements(statements: Statements, dialect: str) -> list[str]:
    chosen: Any = statements[dialect] if isinstance(statements, dict) else statements
    return [chosen] if isinstance(chosen, str) else list(chosen)


async def _run(conn: AsyncConnection, statements: Sequence[str]) -> None:
    for statement in statements:
        await conn.execute(sa.text(statement))


async def _record(table: str, cutoff: datetime, deleted: int) -> None:
    sink = get_hooks().audit
    if sink is None:
        return
    entry = audit_record(
        actor=ACTOR, organization_id=None, action=ACTION, via="internal", outcome="succeeded",
        inputs={"table": table, "older_than": cutoff.isoformat(), "deleted": deleted},
    )
    await asyncio.shield(sink.record(entry))


async def prune_audit_log(
    *, older_than_days: int, dry_run: bool = False, batch: int = BATCH, now: datetime | None = None
) -> Pruned:
    """Delete the audit log entries created more than `older_than_days` days before `now` (UTC), `batch` ids a
    transaction; with `dry_run`, only count them."""
    table: sa.Table = AuditEntry.__table__  # pyright: ignore[reportAttributeAccessIssue]
    cutoff = _cutoff(older_than_days, now)
    first, last = await _bounds(table, cutoff)
    if first is None or last is None:
        return Pruned(table.name, cutoff, 0)
    if dry_run:
        return Pruned(table.name, cutoff, await _count(table, last))
    deleted = 0
    for start in range(first, last + 1, batch):
        async with get_database().engine.begin() as conn:
            deleted += await _delete_range(conn, table, start, start + batch, last)
    await _record(table.name, cutoff, deleted)
    return Pruned(table.name, cutoff, deleted)


async def prune_change_log(
    *,
    older_than_days: int,
    dry_run: bool = False,
    batch: int = BATCH,
    now: datetime | None = None,
    confirm_unguarded: bool = False,
) -> Pruned:
    """Delete the change log entries created more than `older_than_days` days before `now` (UTC), `batch` ids a
    transaction, the append-only triggers dropped and recreated in each one; with `dry_run`, only count them.
    `PruneRefused` on MySQL and MariaDB without `confirm_unguarded` (their DDL commits as it runs)."""
    table: sa.Table = ChangeEntry.__table__  # pyright: ignore[reportAttributeAccessIssue]
    dialect = _dialect()
    if dialect in MYSQL_FAMILY and not dry_run and not confirm_unguarded:
        raise PruneRefused(
            "On MySQL and MariaDB the change log is unguarded while each batch runs (their DDL commits as it runs): "
            "stop the app's writes or accept that, and pass --yes"
        )
    cutoff = _cutoff(older_than_days, now)
    first, last = await _bounds(table, cutoff)
    if first is None or last is None:
        return Pruned(table.name, cutoff, 0)
    if dry_run:
        return Pruned(table.name, cutoff, await _count(table, last))
    drop = [s for trigger in APPEND_ONLY for s in _statements(trigger.drop, dialect)]
    create = [s for trigger in APPEND_ONLY for s in _statements(trigger.create, dialect)]
    deleted = 0
    for start in range(first, last + 1, batch):
        try:
            async with get_database().engine.begin() as conn:
                if dialect == "sqlite":
                    # Python's sqlite3 opens a transaction only before a DML statement: begin it here, so the
                    # trigger drop is part of it and rolls back with a failed batch.
                    await conn.execute(sa.text("BEGIN"))
                await _run(conn, drop)
                deleted += await _delete_range(conn, table, start, start + batch, last)
                await _run(conn, create)
        except BaseException:
            if dialect in MYSQL_FAMILY:
                await _restore_triggers(table)
            raise
    await _record(table.name, cutoff, deleted)
    return Pruned(table.name, cutoff, deleted)


async def _restore_triggers(table: sa.Table) -> None:
    """After a failed batch on MySQL or MariaDB, where the drop has already committed: create whichever append-only
    trigger is missing."""
    async with get_database().engine.begin() as conn:
        found = await conn.execute(
            sa.text(
                "SELECT TRIGGER_NAME FROM information_schema.TRIGGERS "
                "WHERE EVENT_OBJECT_TABLE = :table AND TRIGGER_SCHEMA = DATABASE()"
            ),
            {"table": table.name},
        )
        present = {row[0] for row in found}
        for trigger in APPEND_ONLY:
            if trigger.name not in present:
                await _run(conn, _statements(trigger.create, conn.dialect.name))
