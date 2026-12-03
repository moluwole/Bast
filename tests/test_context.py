import asyncio
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from bast._context import ANONYMOUS, Actor, context, current_context, system
from bast.database import Database
from bast.audit import AuditEntry
from bast.errors import MissingContextError
from bast.organizations import Organization
from tests.support.shop_models import Country, Customer


async def test_current_context_without_context_raises() -> None:
    with pytest.raises(MissingContextError):
        current_context()


async def test_context_sets_and_resets(database: Database) -> None:
    async with context(actor=system("t"), org=1) as ctx:
        assert current_context() is ctx
        assert ctx.organization_id == 1
    with pytest.raises(MissingContextError):
        current_context()


async def test_contexts_isolated_between_tasks(database: Database) -> None:
    async def run(org: int) -> int | None:
        async with context(actor=system("t"), org=org):
            await asyncio.sleep(0)
            return current_context().organization_id

    assert await asyncio.gather(run(1), run(2)) == [1, 2]


async def test_context_resets_on_exception(database: Database) -> None:
    with pytest.raises(RuntimeError):
        async with context(actor=system("t"), org=1):
            raise RuntimeError("boom")
    with pytest.raises(MissingContextError):
        current_context()


async def _count(table: str) -> int:
    async with context(actor=system("t"), org=None) as ctx:
        result = await ctx.session.execute(text(f"SELECT COUNT(*) FROM {table}"))
        return result.scalar_one()


async def _drop(table: str) -> None:
    async with context(actor=system("t"), org=None) as ctx:
        await ctx.session.execute(text(f"DROP TABLE IF EXISTS {table}"))


async def test_context_commits_on_clean_exit(database: Database) -> None:
    async with context(actor=system("t"), org=None) as ctx:
        await ctx.session.execute(text("CREATE TABLE t_commit (id INTEGER)"))
    try:
        async with context(actor=system("t"), org=None) as ctx:
            await ctx.session.execute(text("INSERT INTO t_commit (id) VALUES (1)"))
        assert await _count("t_commit") == 1
    finally:
        await _drop("t_commit")


async def test_context_rolls_back_on_exception(database: Database) -> None:
    async with context(actor=system("t"), org=None) as ctx:
        await ctx.session.execute(text("CREATE TABLE t_rollback (id INTEGER)"))
    try:
        with pytest.raises(RuntimeError):
            async with context(actor=system("t"), org=None) as ctx:
                await ctx.session.execute(text("INSERT INTO t_rollback (id) VALUES (1)"))
                raise RuntimeError("boom")
        assert await _count("t_rollback") == 0
    finally:
        await _drop("t_rollback")


async def test_emit_collects_pending_events(database: Database) -> None:
    async with context(actor=system("t"), org=None) as ctx:
        ctx.emit("a", 1)
        assert ctx.pending_events == [("a", 1)]


def test_system_actor_has_every_role() -> None:
    assert system("x").has_role("manager") is True
    assert ANONYMOUS.has_role("manager") is False
    assert Actor(type="user", id="1", roles=frozenset({"a"})).has_role("a") is True
    assert Actor(type="user", id="1").has_role("a") is False


async def test_deferred_events_are_left_to_the_caller(database: Database) -> None:
    from bast.events import on

    got: list[Any] = []

    @on("thing")
    async def handler(payload: Any) -> None:  # pyright: ignore[reportUnusedFunction]
        got.append(payload)

    async with context(actor=system("t"), org=None, defer_events=True) as ctx:
        ctx.emit("thing", 1)
    assert got == []
    assert ctx.pending_events == [("thing", 1)]


# --- contexts outside the pipeline are audited (I-1) ---------------------------------------------


async def _context_entries() -> list[AuditEntry]:
    async with context(actor=system("reader"), org=None):
        return await AuditEntry.query().order_by("id").get()


async def _org(slug: str) -> int:
    async with context(actor=system("setup"), org=None, label="setup"):
        org = Organization(name=slug, slug=slug)
        await org.save()
        return org.id


async def test_system_context_write_is_audited_once(database: Database) -> None:
    org = await _org("acme")
    async with context(actor=system("seed"), org=org, label="seed"):
        await Customer(name="Ada", email="ada@example.com").save()
        await Customer(name="Bob", email="bob@example.com").save()
    [entry] = [e for e in await _context_entries() if e.action == "seed"]
    assert (entry.actor_type, entry.actor_id) == ("system", "seed")
    assert (entry.via, entry.outcome, entry.error) == ("internal", "succeeded", None)
    assert entry.organization_id == org


async def test_context_label_defaults_to_context(database: Database) -> None:
    async with context(actor=system("seed"), org=None):
        await Country(name="Ghana", code="GH").save()
    assert [e.action for e in await _context_entries()] == ["context"]


async def test_read_only_context_writes_no_audit_entry(database: Database) -> None:
    async with context(actor=system("seed"), org=None):
        await Country.query().get()
    assert await _context_entries() == []


async def test_rolled_back_context_write_is_audited_as_failed(database: Database) -> None:
    with pytest.raises(RuntimeError):
        async with context(actor=system("seed"), org=None, label="seed"):
            await Country(name="Ghana", code="GH").save()
            raise RuntimeError("boom")
    [entry] = await _context_entries()
    assert (entry.action, entry.outcome, entry.error) == ("seed", "failed", "RuntimeError")
    async with context(actor=system("reader"), org=None):
        assert await Country.query().get() == []


async def test_database_error_escapes_a_context_unchanged(database: Database) -> None:
    """Only the pipeline turns constraint violations into InvalidInput; a context opened directly
    lets the database's own error escape (and audits the rolled-back write by its class name)."""
    insert = text("INSERT INTO organizations (name, slug) VALUES ('Acme', 'acme')")
    with pytest.raises(IntegrityError):
        async with context(actor=system("seed"), org=None, label="seed") as ctx:
            await ctx.session.execute(insert)
            await ctx.session.execute(insert)
    [entry] = await _context_entries()
    assert (entry.action, entry.outcome, entry.error) == ("seed", "failed", "IntegrityError")


async def test_bulk_statement_counts_as_a_write(database: Database) -> None:
    async with context(actor=system("seed"), org=None, label="raw") as ctx:
        await ctx.session.execute(text("CREATE TABLE t_raw (id INTEGER)"))
    try:
        assert [e.action for e in await _context_entries()] == ["raw"]
    finally:
        await _drop("t_raw")


async def test_bast_context_is_the_public_escape_hatch(database: Database) -> None:
    import bast
    async with bast.context(org=None, actor=bast.system("seed-script"), label="seed-script"):
        await Country(name="Ghana", code="GH").save()
    [entry] = await _context_entries()
    assert (entry.action, entry.actor_id) == ("seed-script", "seed-script")
