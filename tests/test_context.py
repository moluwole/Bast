import asyncio
from typing import Any

import pytest
from sqlalchemy import text

from bast.context import ANONYMOUS, Actor, context, current_context, system
from bast.db import Database
from bast.errors import MissingContextError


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
