"""Search and soft delete (17tnw2bu95x): a soft delete removes the row's entry, as a hard delete does, and a restore
writes it again, on the database backend and an external one (`memory`). A reindex reads through the scoped select,
so a row deleted behind Bast's back loses its entry, and is not rebuilt."""

import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, update

from bast import Bast, Settings
from bast._context import context, current_context, system
from bast.database import engine as bast_db
from bast.database.dialect import dialect_name
from bast.models import registry
from bast.search import runtime
from bast.search.drivers import EntryKey
from bast.search.reindex import reindex_inline
from bast.search.tables import create_search_tables, drop_search_tables, entries
from bast.testing.database import full_text_installed
from bast.testing.search import wait_for_full_text
from tests.conftest import ALL_FEATURES
from tests.search.conftest import SECRET

APP = "tests.apps.searchsoft"
SYSTEM = system("test")


@pytest.fixture(params=["database", "memory"])
async def app(request: pytest.FixtureRequest, tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    sys.modules.pop(APP, None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/search.db"
    settings = Settings(_env_file=None, database_url=url, app_key=SECRET, search_backend=request.param)  # pyright: ignore[reportCallIssue]
    built = Bast(modules=[APP], features=(*ALL_FEATURES, "search"), settings=settings)
    engine = built.database.engine
    async with engine.connect() as conn:
        mssql = dialect_name(conn) == "mssql"
    if mssql and request.param == "database" and not await full_text_installed(engine):
        await engine.dispose()
        bast_db.reset()
        pytest.skip("SQL Server's Full-Text Search component is not installed here")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(registry.metadata.create_all)
            if request.param == "database":
                await create_search_tables(conn, "english")
            await conn.commit()
        yield built
    finally:
        async with engine.connect() as conn:
            if request.param == "database":
                await drop_search_tables(conn)
            await conn.run_sync(registry.metadata.drop_all)
            await conn.commit()
        await engine.dispose()
        bast_db.reset()


def memo() -> Any:
    import tests.apps.searchsoft as module

    return module.Memo


async def make(title: str) -> int:
    async with context(actor=SYSTEM, org=None):
        record = memo()(title=title)
        await record.save()
        return record.id


async def found(q: str) -> list[int]:
    async with context(actor=SYSTEM, org=None):
        if runtime().driver.kind == "in_database":
            await wait_for_full_text(current_context().session)
        page = await memo().search(q)
    return sorted(hit.record.id for hit in page.hits)


async def indexed(app: Bast, record_id: int) -> bool:
    """Whether the backend holds an entry for the record (asked of the driver itself, past any scoping)."""
    driver: Any = runtime().driver
    if driver.kind == "external":
        return EntryKey("Memo", record_id) in driver._organization  # pyright: ignore[reportPrivateUsage]
    async with app.database.engine.connect() as conn:
        statement = select(func.count()).select_from(entries).where(entries.c.model == "Memo", entries.c.record_id == record_id)
        return bool(await conn.scalar(statement))


async def test_soft_delete_removes_from_search_and_restore_reindexes(app: Bast) -> None:
    kept, gone = await make("Late fee schedule"), await make("Late fee waiver")
    assert await found("late fee") == [kept, gone]
    async with context(actor=SYSTEM, org=None):
        await (await memo().find_or_fail(gone)).soft_delete()
    assert await found("late fee") == [kept]
    assert not await indexed(app, gone)
    async with context(actor=SYSTEM, org=None):
        await (await memo().only_deleted().where(id=gone).first()).restore()
    assert await indexed(app, gone)
    assert await found("late fee") == [kept, gone]


async def test_an_edit_of_a_soft_deleted_row_is_not_indexed(app: Bast) -> None:
    gone = await make("Late fee waiver")
    async with context(actor=SYSTEM, org=None):
        await (await memo().find_or_fail(gone)).soft_delete()
    async with context(actor=SYSTEM, org=None):
        record = await memo().only_deleted().where(id=gone).first()
        record.title = "Late fee refund"
        await record.save()
    assert not await indexed(app, gone)


async def test_a_reindex_removes_the_entry_of_a_row_deleted_behind_bast(app: Bast) -> None:
    kept, gone = await make("Late fee schedule"), await make("Late fee waiver")
    table = memo().__table__
    async with app.database.engine.begin() as conn:  # raw SQL the indexer never saw
        await conn.execute(update(table).where(table.c.id == gone).values(is_deleted=True))
    assert await indexed(app, gone)
    lines: list[str] = []
    await reindex_inline(None, None, echo=lines.append)
    assert not await indexed(app, gone)
    assert await indexed(app, kept)
    assert lines[-1] == "Reindexed 1 record"
