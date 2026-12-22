"""Pruning both audit logs (17tnw2bvnj4): `bast.database.retention.prune`, on the audit log and on the change log with
its triggers, as `panther audit:prune` runs it. Nothing is deleted except by these, run as the role that owns the tables; the change log's
append-only triggers are dropped and recreated in each batch's own transaction, so they are back after every batch
and after a failure."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from bast._context import context, system
from bast.audit import AuditEntry
from bast.change_log import APPEND_ONLY, ChangeEntry
from bast.database import Database
from bast.database.retention import Pruned, PruneRefused, prune

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
SYSTEM = system("test")


async def prune_audit_log(**options: Any) -> Pruned:
    """As `panther audit:prune` runs it."""
    return await prune(AuditEntry.__table__, **options)  # pyright: ignore[reportAttributeAccessIssue]


async def prune_change_log(**options: Any) -> Pruned:
    """As `panther audit:prune --change-log --yes` runs it (`--yes` is needed on MySQL and MariaDB, refused there
    without it: `test_mysql_and_mariadb_need_the_unguarded_window_accepted`)."""
    options.setdefault("confirm_unguarded", True)
    return await prune(ChangeEntry.__table__, triggers=APPEND_ONLY, **options)  # pyright: ignore[reportAttributeAccessIssue]


async def _refuses_delete(database: Database) -> None:
    """The change log's append-only triggers are in place: deleting any row is refused."""
    async with context(actor=SYSTEM, org=None):
        ids = [entry.id for entry in await ChangeEntry.query().get()]
    with pytest.raises(DBAPIError, match="bast_changes is append-only"):
        async with database.engine.begin() as conn:
            await conn.execute(sa.text("DELETE FROM bast_changes WHERE id = :id"), {"id": ids[0]})


async def _prune_entries() -> list[AuditEntry]:
    async with context(actor=SYSTEM, org=None):
        return list(await AuditEntry.where(action="audit.prune").get())


def _audit_row(created: datetime, **values: Any) -> dict[str, Any]:
    return {
        "actor_type": "system", "actor_id": "seed", "action": "seed", "via": "internal", "record_id": None,
        "inputs": {}, "outcome": "succeeded", "created_at": created, "updated_at": created, **values,
    }


def _change_row(created: datetime) -> dict[str, Any]:
    return {
        "action": "updated", "target_type": "products", "target_id": 7, "organization_id": None, "actor_type": "user",
        "actor_id": "1", "via": "internal", "changes": {}, "metadata": {}, "created_at": created, "updated_at": created,
    }


async def _seed(database: Database, table: sa.Table, rows: list[dict[str, Any]], ids: list[int] | None = None) -> None:
    async with database.engine.begin() as conn:
        for index, row in enumerate(rows):
            values = row if ids is None else {**row, "id": ids[index]}
            await conn.execute(table.insert().values(**values))


async def _ages(model: Any) -> list[int]:
    """The age in days, from NOW, of every entry left, by id (the prune's own entry excluded)."""
    async with context(actor=SYSTEM, org=None):
        rows = await model.query().order_by("id").get()
    return [(NOW - (r.created_at if r.created_at.tzinfo else r.created_at.replace(tzinfo=UTC))).days for r in rows if getattr(r, "action", "") != "audit.prune"]


async def test_prunes_only_entries_older_than_the_cut_off_across_batches_and_gaps(database: Database) -> None:
    ages = [400, 399, 380, 366, 365, 364, 10, 0]
    ids = [1, 2, 5, 9, 10, 11, 20, 21]  # gaps: batches of 3 over a sparse id range
    await _seed(database, AuditEntry.__table__, [_audit_row(NOW - timedelta(days=age, hours=1)) for age in ages], ids)
    pruned = await prune_audit_log(older_than_days=365, batch=3, now=NOW)
    assert pruned == Pruned(table="bast_audit_entries", cutoff=NOW - timedelta(days=365), deleted=5)
    assert await _ages(AuditEntry) == [364, 10, 0]


async def test_a_dry_run_deletes_nothing(database: Database) -> None:
    await _seed(database, AuditEntry.__table__, [_audit_row(NOW - timedelta(days=d)) for d in (500, 400, 1)])
    pruned = await prune_audit_log(older_than_days=365, dry_run=True, now=NOW)
    assert pruned.deleted == 2
    assert await _ages(AuditEntry) == [500, 400, 1]
    async with context(actor=SYSTEM, org=None):
        assert await AuditEntry.where(action="audit.prune").get() == []


async def test_nothing_to_prune(database: Database) -> None:
    await _seed(database, AuditEntry.__table__, [_audit_row(NOW - timedelta(days=1))])
    assert (await prune_audit_log(older_than_days=365, now=NOW)).deleted == 0
    assert (await prune_audit_log(older_than_days=365, now=NOW, dry_run=True)).deleted == 0


async def test_an_empty_table(database: Database) -> None:
    assert (await prune_audit_log(older_than_days=30, now=NOW)).deleted == 0


async def test_the_prune_leaves_an_entry_of_its_own(database: Database) -> None:
    await _seed(database, AuditEntry.__table__, [_audit_row(NOW - timedelta(days=d)) for d in (500, 400, 1)])
    await prune_audit_log(older_than_days=365, now=NOW)
    async with context(actor=SYSTEM, org=None):
        [entry] = await AuditEntry.where(action="audit.prune").get()
    assert (entry.actor_type, entry.actor_id, entry.via, entry.outcome) == ("system", "audit-prune", "internal", "succeeded")
    assert entry.inputs == {"table": "bast_audit_entries", "older_than": (NOW - timedelta(days=365)).isoformat(), "deleted": 2}


async def test_the_days_must_be_positive(database: Database) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        await prune_audit_log(older_than_days=0, now=NOW)


async def test_the_change_log_is_pruned_and_its_triggers_are_back(database: Database) -> None:
    await _seed(database, ChangeEntry.__table__, [_change_row(NOW - timedelta(days=d)) for d in (900, 800, 700, 400, 10)])
    pruned = await prune_change_log(older_than_days=365, batch=2, now=NOW)
    assert (pruned.table, pruned.deleted) == ("bast_changes", 4)
    assert await _ages(ChangeEntry) == [10]
    async with context(actor=SYSTEM, org=None):
        [left] = await ChangeEntry.query().get()
    with pytest.raises(DBAPIError, match="bast_changes is append-only"):
        async with database.engine.begin() as conn:
            await conn.execute(sa.text("DELETE FROM bast_changes WHERE id = :id"), {"id": left.id})
    with pytest.raises(DBAPIError, match="bast_changes is append-only"):
        async with database.engine.begin() as conn:
            await conn.execute(sa.text("UPDATE bast_changes SET action = 'x' WHERE id = :id"), {"id": left.id})
    async with context(actor=SYSTEM, org=None):
        [entry] = await AuditEntry.where(action="audit.prune").get()
    assert entry.inputs["table"] == "bast_changes"


async def test_a_change_log_dry_run_leaves_the_rows(database: Database) -> None:
    await _seed(database, ChangeEntry.__table__, [_change_row(NOW - timedelta(days=d)) for d in (900, 10)])
    assert (await prune_change_log(older_than_days=365, dry_run=True, now=NOW)).deleted == 1
    assert await _ages(ChangeEntry) == [900, 10]


async def test_a_failed_batch_keeps_the_triggers(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    import bast.database.retention as retention

    await _seed(database, ChangeEntry.__table__, [_change_row(NOW - timedelta(days=d)) for d in (900, 800, 10)])
    calls = 0
    real = retention._delete_range  # pyright: ignore[reportPrivateUsage]

    async def failing(*args: Any, **kwargs: Any) -> int:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("lost the connection")
        return await real(*args, **kwargs)

    monkeypatch.setattr(retention, "_delete_range", failing)
    with pytest.raises(RuntimeError, match="lost the connection"):
        await prune_change_log(older_than_days=365, batch=1, now=NOW)
    assert await _ages(ChangeEntry) == [800, 10]  # the first batch committed, the second rolled back
    async with context(actor=SYSTEM, org=None):
        ids = [entry.id for entry in await ChangeEntry.query().get()]
    with pytest.raises(DBAPIError, match="bast_changes is append-only"):
        async with database.engine.begin() as conn:
            await conn.execute(sa.text("DELETE FROM bast_changes WHERE id = :id"), {"id": ids[0]})


async def test_mysql_and_mariadb_need_the_unguarded_window_accepted(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    import bast.database.retention as retention

    await _seed(database, ChangeEntry.__table__, [_change_row(NOW - timedelta(days=900))])
    for name in ("mysql", "mariadb"):
        monkeypatch.setattr(retention, "_dialect", lambda: name)
        with pytest.raises(PruneRefused, match="--yes"):
            await prune_change_log(older_than_days=365, now=NOW, confirm_unguarded=False)
    assert await _ages(ChangeEntry) == [900]


async def test_an_entry_newer_than_the_cut_off_stays_whatever_its_id(database: Database) -> None:
    # A clock set back, or rows imported with their own dates: ids do not always rise with created_at.
    await _seed(database, AuditEntry.__table__, [_audit_row(NOW - timedelta(days=d)) for d in (500, 1, 2000, 0)])
    assert (await prune_audit_log(older_than_days=365, now=NOW, dry_run=True)).deleted == 2
    assert (await prune_audit_log(older_than_days=365, batch=1, now=NOW)).deleted == 2
    assert await _ages(AuditEntry) == [1, 0]


async def test_a_change_log_entry_newer_than_the_cut_off_stays_whatever_its_id(database: Database) -> None:
    await _seed(database, ChangeEntry.__table__, [_change_row(NOW - timedelta(days=d)) for d in (500, 1, 2000)])
    assert (await prune_change_log(older_than_days=365, now=NOW)).deleted == 2
    assert await _ages(ChangeEntry) == [1]


async def test_a_prune_that_fails_partway_records_what_it_deleted(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bast.database.retention as retention

    await _seed(database, AuditEntry.__table__, [_audit_row(NOW - timedelta(days=d)) for d in (900, 800, 10)])
    calls = 0
    real = retention._delete_range  # pyright: ignore[reportPrivateUsage]

    async def failing(*args: Any, **kwargs: Any) -> int:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("lost the connection")
        return await real(*args, **kwargs)

    monkeypatch.setattr(retention, "_delete_range", failing)
    with pytest.raises(RuntimeError, match="lost the connection"):
        await prune_audit_log(older_than_days=365, batch=1, now=NOW)
    [entry] = await _prune_entries()
    assert (entry.outcome, entry.error, entry.inputs["deleted"]) == ("failed", "RuntimeError", 1)


async def test_a_rolled_back_batch_is_not_counted(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    # The second batch deletes, then fails recreating the triggers: its transaction rolls back, its row stays, and
    # the prune's entry counts only the first batch.
    import bast.database.retention as retention

    if database.engine.dialect.name in ("mysql", "mariadb"):
        pytest.skip("there the trigger DDL commits the batch's delete")
    await _seed(database, ChangeEntry.__table__, [_change_row(NOW - timedelta(days=d)) for d in (900, 800, 10)])
    calls = 0
    real = retention._run  # pyright: ignore[reportPrivateUsage]

    async def failing(conn: Any, statements: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 4:  # drop, create; drop, then this create
            raise RuntimeError("lost the connection")
        await real(conn, statements)

    monkeypatch.setattr(retention, "_run", failing)
    with pytest.raises(RuntimeError, match="lost the connection"):
        await prune_change_log(older_than_days=365, batch=1, now=NOW)
    assert await _ages(ChangeEntry) == [800, 10]
    [entry] = await _prune_entries()
    assert (entry.outcome, entry.inputs["deleted"]) == ("failed", 1)


async def test_a_prune_that_fails_before_deleting_records_nothing(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bast.database.retention as retention

    await _seed(database, AuditEntry.__table__, [_audit_row(NOW - timedelta(days=900))])

    async def failing(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("lost the connection")

    monkeypatch.setattr(retention, "_delete_range", failing)
    with pytest.raises(RuntimeError):
        await prune_audit_log(older_than_days=365, now=NOW)
    assert await _prune_entries() == []


async def _drop_trigger(database: Database, name: str) -> None:
    async with database.engine.begin() as conn:
        await conn.execute(sa.text(f"DROP TRIGGER {name}"))


async def test_on_mysql_a_trigger_left_missing_is_restored_before_the_prune(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A run killed between its drop and its create (MySQL commits DDL as it runs) left the table unguarded: the next
    # run puts the triggers back first instead of failing on the drop of one that is not there.
    import bast.database.retention as retention

    if database.engine.dialect.name != "sqlite":
        pytest.skip("simulates MySQL's committed DDL on SQLite")
    await _seed(database, ChangeEntry.__table__, [_change_row(NOW - timedelta(days=d)) for d in (900, 10)])
    await _drop_trigger(database, "bast_changes_no_delete")
    monkeypatch.setattr(retention, "_dialect", lambda: "mysql")
    assert (await prune_change_log(older_than_days=365, now=NOW)).deleted == 1
    await _refuses_delete(database)


async def test_on_mysql_a_missing_trigger_is_restored_with_nothing_to_prune(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bast.database.retention as retention

    if database.engine.dialect.name != "sqlite":
        pytest.skip("simulates MySQL's committed DDL on SQLite")
    await _seed(database, ChangeEntry.__table__, [_change_row(NOW - timedelta(days=10))])
    await _drop_trigger(database, "bast_changes_no_delete")
    monkeypatch.setattr(retention, "_dialect", lambda: "mysql")
    assert (await prune_change_log(older_than_days=365, now=NOW)).deleted == 0
    await _refuses_delete(database)


async def test_a_sink_that_fails_on_the_failure_entry_leaves_the_batch_error(
    database: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import bast.database.retention as retention
    from bast.hooks import get_hooks

    await _seed(database, AuditEntry.__table__, [_audit_row(NOW - timedelta(days=d)) for d in (900, 800)])
    calls = 0
    real = retention._delete_range  # pyright: ignore[reportPrivateUsage]

    async def failing(*args: Any, **kwargs: Any) -> int:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("lost the connection")
        return await real(*args, **kwargs)

    class BrokenSink:
        async def record(self, entry: Any) -> None:
            raise ConnectionError("the sink is gone too")

    monkeypatch.setattr(retention, "_delete_range", failing)
    monkeypatch.setattr(get_hooks(), "audit", BrokenSink())
    with pytest.raises(RuntimeError, match="lost the connection"):
        await prune_audit_log(older_than_days=365, batch=1, now=NOW)
    assert "deleted 1" in caplog.text


async def test_a_sink_that_fails_after_a_prune_leaves_the_count_in_the_log(
    database: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from bast.hooks import get_hooks

    await _seed(database, AuditEntry.__table__, [_audit_row(NOW - timedelta(days=900))])

    class BrokenSink:
        async def record(self, entry: Any) -> None:
            raise ConnectionError("the sink is gone")

    monkeypatch.setattr(get_hooks(), "audit", BrokenSink())
    with pytest.raises(ConnectionError, match="the sink is gone"):
        await prune_audit_log(older_than_days=365, now=NOW)
    assert "deleted 1" in caplog.text
    assert await _ages(AuditEntry) == []


async def test_on_mysql_a_failed_batch_restores_the_triggers(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    # On SQLite without its BEGIN the drop commits at once, as on MySQL: the restore after the failure is what puts
    # the triggers back.
    import bast.database.retention as retention

    if database.engine.dialect.name != "sqlite":
        pytest.skip("simulates MySQL's committed DDL on SQLite")
    await _seed(database, ChangeEntry.__table__, [_change_row(NOW - timedelta(days=d)) for d in (900, 800, 10)])
    monkeypatch.setattr(retention, "_dialect", lambda: "mysql")

    async def failing(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("lost the connection")

    monkeypatch.setattr(retention, "_delete_range", failing)
    with pytest.raises(RuntimeError, match="lost the connection"):
        await prune_change_log(older_than_days=365, now=NOW)
    await _refuses_delete(database)
