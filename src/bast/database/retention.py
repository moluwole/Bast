"""Pruning an append-only log table of entries older than a cut-off, for `panther audit:prune` (17tnw2bvnj4): the
audit log (`bast_audit_entries`) and the change log (`bast_changes`, with its append-only triggers).

Nothing calls this on its own: the retention settings (`AUDIT_RETENTION_DAYS`, `CHANGE_LOG_RETENTION_DAYS`) are only
the command's default cut-off, and an entry is deleted only when the command runs. It runs on `DATABASE_URL`, which
should name the role that owns the tables: the app's own role keeps `INSERT` and `SELECT` only.

A table is pruned in primary-key ranges. The smallest and largest ids of the entries older than the cut-off are
found once, then ranges of `batch` ids between them are deleted, each range in its own transaction, so no
transaction runs long. `created_at` decides what goes: each delete also requires it before the cut-off, so an entry
with a newer `created_at` stays whatever its id (a clock set back, rows imported with their own dates); the id range
only bounds each statement. A batch counts once it has committed; a prune that fails after some did records them. For a table with `triggers` (the change log's
`bast.change_log.APPEND_ONLY`) each range's transaction drops them, deletes, and recreates them with Bast's own
statements: an app's write waits for one batch at most, and the triggers are back after every commit. PostgreSQL,
SQLite and SQL Server roll the drop back with a failed batch (on SQLite the batch opens its transaction with `BEGIN`
before the drop, since Python's driver would otherwise run the drop on its own). MySQL and MariaDB commit DDL as it
runs, so there the table is unguarded while each batch runs: the caller must accept that (`confirm_unguarded`), and a
failed batch recreates the triggers.

A prune that deleted leaves one audit entry of its own (`audit.prune`, the system actor `audit-prune`).

This module is part of the database layer: it imports only the kernel, and is handed the table and its triggers.
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Protocol

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection

from bast._context import shielded, system
from bast._dialects import MYSQL_FAMILY
from bast.database.engine import get_database
from bast.hooks import audit_record, get_hooks

type Statements = str | Sequence[str] | Mapping[str, str | Sequence[str]]
"""As `bast.models.table_schema.Statements`: one statement or a list, or a dict of either by database."""


class Guard(Protocol):
    """A trigger that keeps the table append-only (`bast.models.table_schema.Trigger`)."""

    @property
    def name(self) -> str: ...
    @property
    def create(self) -> Statements: ...
    @property
    def drop(self) -> Statements: ...


_log = logging.getLogger("bast.audit")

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
    """The smallest and the largest id of an entry created before `cutoff` (None, None: nothing to prune)."""
    async with get_database().engine.connect() as conn:
        older = sa.select(sa.func.min(table.c.id), sa.func.max(table.c.id)).where(table.c.created_at < cutoff)
        first, last = (await conn.execute(older)).one()
    return first, last


async def _count(table: sa.Table, cutoff: datetime) -> int:
    async with get_database().engine.connect() as conn:
        older = sa.select(sa.func.count()).select_from(table).where(table.c.created_at < cutoff)
        return int((await conn.execute(older)).scalar() or 0)


async def _delete_range(conn: AsyncConnection, table: sa.Table, start: int, stop: int, cutoff: datetime) -> int:
    """Delete the entries created before `cutoff` with ids in `[start, stop)`; how many went. The id range bounds
    the statement; `created_at` keeps an entry newer than the cut-off whatever its id (a clock set back, an import)."""
    result = await conn.execute(
        table.delete().where(table.c.id >= start, table.c.id < stop, table.c.created_at < cutoff)
    )
    return result.rowcount


def _statements(statements: Statements, dialect: str) -> list[str]:
    chosen = statements[dialect] if isinstance(statements, Mapping) else statements
    return [chosen] if isinstance(chosen, str) else list(chosen)


async def _run(conn: AsyncConnection, statements: Sequence[str]) -> None:
    for statement in statements:
        await conn.execute(sa.text(statement))


async def _record(table: str, cutoff: datetime, deleted: int, error: BaseException | None = None) -> None:
    """The prune's own entry: `succeeded`, or `failed` with the error's class when a batch failed after others had
    committed (what went is still recorded)."""
    sink = get_hooks().audit
    if sink is None:
        return
    entry = audit_record(
        actor=ACTOR, organization_id=None, action=ACTION, via="internal",
        outcome="succeeded" if error is None else "failed", error=None if error is None else type(error).__name__,
        inputs={"table": table, "older_than": cutoff.isoformat(), "deleted": deleted},
    )
    await shielded(sink.record(entry), what=f"The audit entry of a prune of {table}")


async def prune(
    table: sa.Table,
    *,
    older_than_days: int,
    triggers: Sequence[Guard] = (),
    dry_run: bool = False,
    batch: int = BATCH,
    now: datetime | None = None,
    confirm_unguarded: bool = False,
) -> Pruned:
    """Delete the rows of `table` created more than `older_than_days` days before `now` (UTC), `batch` ids a
    transaction, `triggers` dropped and recreated in each one; with `dry_run`, only count them. `PruneRefused` with
    `triggers` on MySQL and MariaDB without `confirm_unguarded` (their DDL commits as it runs)."""
    dialect = _dialect()  # decides what is safe: the refusal, the BEGIN, the restore
    sql = get_database().engine.dialect.name  # picks each statement's SQL (the same database outside the tests)
    if triggers and dialect in MYSQL_FAMILY and not dry_run and not confirm_unguarded:
        raise PruneRefused(
            f"On MySQL and MariaDB {table.name} is unguarded while each batch runs (their DDL commits as it runs): "
            "stop the app's writes or accept that, and pass --yes"
        )
    cutoff = _cutoff(older_than_days, now)
    unguarded = bool(triggers) and dialect in MYSQL_FAMILY
    if unguarded and not dry_run:
        # A run killed between a drop and its create left a trigger missing (the drop had committed): put it back
        # first, even with nothing to prune, so this run neither leaves the table unguarded nor fails on dropping a
        # trigger that is not there.
        await _restore_triggers(table, triggers)
    first, last = await _bounds(table, cutoff)
    if first is None or last is None:
        return Pruned(table.name, cutoff, 0)
    if dry_run:
        return Pruned(table.name, cutoff, await _count(table, cutoff))
    drop = [s for trigger in triggers for s in _statements(trigger.drop, sql)]
    create = [s for trigger in triggers for s in _statements(trigger.create, sql)]
    deleted = 0
    try:
        for start in range(first, last + 1, batch):
            try:
                async with get_database().engine.begin() as conn:
                    if triggers and dialect == "sqlite":
                        # Python's sqlite3 opens a transaction only before a DML statement: begin it here, so the
                        # trigger drop is part of it and rolls back with a failed batch.
                        await conn.execute(sa.text("BEGIN"))
                    await _run(conn, drop)
                    went = await _delete_range(conn, table, start, start + batch, cutoff)
                    if unguarded:
                        deleted += went  # the trigger DDL that follows commits the delete on MySQL and MariaDB
                    await _run(conn, create)
                if not unguarded:
                    deleted += went  # counted once the batch has committed: a rolled-back batch deleted nothing
            except BaseException:
                if unguarded:
                    await _restore_after_failure(table, triggers)
                raise
    except BaseException as exc:
        if deleted:
            try:
                await _record(table.name, cutoff, deleted, exc)
            except Exception:
                # The same lost connection, often: the batch's own error is the one to raise, and the count is logged.
                _log.exception("audit.prune on %s deleted %d entries before failing, and could not record it", table.name, deleted)
        raise
    try:
        await _record(table.name, cutoff, deleted)
    except Exception:
        _log.error("audit.prune on %s deleted %d entries, and could not record it", table.name, deleted)
        raise
    return Pruned(table.name, cutoff, deleted)


async def _restore_after_failure(table: sa.Table, triggers: Sequence[Guard]) -> None:
    """`_restore_triggers` after a failed batch: if it fails too (the same lost connection), say so and let the
    batch's own error be the one raised."""
    try:
        await _restore_triggers(table, triggers)
    except Exception:
        _log.exception(
            "%s may be missing its append-only triggers: the next 'panther audit:prune --change-log --yes' puts them back",
            table.name,
        )


async def _present(conn: AsyncConnection, table: sa.Table) -> set[str]:
    """The names of the triggers on `table`."""
    if conn.dialect.name == "sqlite":
        query = "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = :table"
    else:
        query = (
            "SELECT TRIGGER_NAME FROM information_schema.TRIGGERS "
            "WHERE EVENT_OBJECT_TABLE = :table AND TRIGGER_SCHEMA = DATABASE()"
        )
    return {row[0] for row in await conn.execute(sa.text(query), {"table": table.name})}


async def _restore_triggers(table: sa.Table, triggers: Sequence[Guard]) -> None:
    """On MySQL and MariaDB, where a drop commits as it runs: create whichever of `triggers` is missing (before a
    run, after a killed one; after a failed batch)."""
    async with get_database().engine.begin() as conn:
        present = await _present(conn, table)
        for trigger in triggers:
            if trigger.name not in present:
                await _run(conn, _statements(trigger.create, conn.dialect.name))
