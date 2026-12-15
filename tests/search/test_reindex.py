"""`panther search:reindex`, in process (tests/apps/searchshop.py on the database backend, searchmemory.py on the
`memory` one): entries are rebuilt from the records, in one organization or all of them, inline or as the
`ReindexSearch` job; each model's declaration fingerprint is saved, and startup warns when one differs or refuses
when the search tables are missing."""

import logging
import os
import re
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, func, insert, select

from bast import Bast, PolicyDenied, Settings, policies
from bast._context import Actor, context, current_context, system
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.jobs import run_pending
from bast.jobs.runtime import runtime as jobs_runtime
from bast.models import registry
from bast.organizations import Organization
from bast.search import runtime
from bast.search.reindex import ReindexRefused, ReindexSearch, queue_reindex, reindex_inline  # registers the job before an app is built
from bast.search.terms import parse_terms
from bast.search.tables import create_search_tables, drop_search_tables, entries, state
from bast.testing.search import wait_for_full_text
from tests.conftest import ALL_FEATURES
from tests.search.conftest import SEARCHSHOP, SECRET

SYSTEM = system("test")
CLERK = Actor(type="user", id="clerk", roles=frozenset({"clerk"}))


def shop() -> Any:
    import tests.apps.searchshop as module

    return module


async def make_org(name: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=name, slug=name)
        await org.save()
        return org.id


async def make_contract(org: int, title: str) -> int:
    async with context(actor=SYSTEM, org=org):
        customer = shop().Customer(name="Ada")
        await customer.save()
        contract = shop().Contract(title=title, customer_id=customer.id)
        await contract.save()
        return contract.id


async def make_article(title: str) -> int:
    async with context(actor=SYSTEM, org=None):
        article = shop().Article(title=title)
        await article.save()
        return article.id


async def found(org: int | None, q: str, model: str = "Contract") -> list[int]:
    async with context(actor=CLERK, org=org):
        await wait_for_full_text(current_context().session)
        page = await getattr(shop(), model).search(q)
    return [hit.record.id for hit in page.hits]


async def entry_count(app: Bast, **where: Any) -> int:
    async with app.database.engine.connect() as conn:
        conditions = [entries.c[name] == value for name, value in where.items()]
        return int(await conn.scalar(select(func.count()).select_from(entries).where(*conditions)) or 0)


async def wipe_entries(app: Bast) -> None:
    async with app.database.engine.begin() as conn:
        await conn.execute(delete(entries))


async def stored_state(app: Bast) -> dict[str, str]:
    async with app.database.engine.connect() as conn:
        return {row.key: row.value for row in await conn.execute(select(state))}


async def reindex(model: str | None = None, organization_id: int | None = None) -> list[str]:
    lines: list[str] = []
    await reindex_inline(model, organization_id, echo=lines.append)
    return lines


async def test_reindex_inline_rebuilds(searchshop: Bast) -> None:
    acme, globex = await make_org("acme"), await make_org("globex")
    first = await make_contract(acme, "Late fee schedule")
    second = await make_contract(globex, "Late fee waiver")
    article = await make_article("Late fee guide")
    await wipe_entries(searchshop)
    async with searchshop.database.engine.begin() as conn:  # an entry whose record no longer exists
        await conn.execute(insert(entries).values(model="Contract", record_id=9999, organization_id=acme, text_1="late fee"))
    assert await found(acme, "late fee") == []

    lines = await reindex()

    assert await found(acme, "late fee") == [first]
    assert await found(globex, "late fee") == [second]
    assert await found(None, "late fee", "Article") == [article]
    assert await entry_count(searchshop, record_id=9999) == 0
    assert lines[-1] == "Reindexed 3 records"
    assert any("Contract" in line for line in lines)
    fingerprints = await stored_state(searchshop)
    assert fingerprints["fingerprint:Contract"] == shop().Contract.__bast__.search.fingerprint
    assert fingerprints["fingerprint:Article"] == shop().Article.__bast__.search.fingerprint


async def test_reindex_one_org(searchshop: Bast) -> None:
    acme, globex = await make_org("acme"), await make_org("globex")
    first = await make_contract(acme, "Late fee schedule")
    await make_contract(globex, "Late fee waiver")
    await make_article("Late fee guide")
    await wipe_entries(searchshop)

    lines = await reindex("Contract", acme)

    assert await found(acme, "late fee") == [first]
    assert await found(globex, "late fee") == []
    assert await entry_count(searchshop, model="Article") == 0
    assert lines[-1] == "Reindexed 1 record"
    assert await stored_state(searchshop) == {}  # the other organizations' entries were not rebuilt


async def test_a_one_organization_reindex_leaves_the_warning_on(
    searchshop: Bast, caplog: pytest.LogCaptureFixture
) -> None:
    acme = await make_org("acme")
    await reindex()
    async with searchshop.database.engine.begin() as conn:
        await conn.execute(state.update().where(state.c.key == "fingerprint:Contract").values(value="0123456789abcdef"))
    await reindex("Contract", acme)
    caplog.set_level(logging.WARNING)
    await start(searchshop)
    warnings = [r.getMessage() for r in caplog.records if "search:reindex" in r.getMessage()]
    assert warnings == ["Contract's search declaration changed: run 'panther search:reindex Contract'"]


async def test_reindex_refuses_an_unknown_model(searchshop: Bast) -> None:
    with pytest.raises(ReindexRefused, match="Customer is not a searchable model; searchable models: Article, Contract"):
        await reindex("Customer")
    with pytest.raises(ReindexRefused, match="Article is a global model: it has no organization"):
        await reindex("Article", 1)


async def test_reindex_drops_the_entry_of_a_record_left_without_text(searchshop: Bast) -> None:
    """A record raw SQL left with no searched text loses its entry; a record that has text keeps its own."""
    acme = await make_org("acme")
    kept = await make_contract(acme, "Late fee schedule")
    emptied = await make_contract(acme, "Late fee waiver")
    async with searchshop.database.engine.begin() as conn:  # raw SQL the indexer never saw
        await conn.execute(shop().Contract.__table__.update().where(shop().Contract.__table__.c.id == emptied).values(title=" "))
    await reindex("Contract")
    assert await found(acme, "late fee") == [kept]
    assert await entry_count(searchshop, record_id=emptied, model="Contract") == 0


async def test_a_reindex_never_overwrites_a_concurrent_edit_with_stale_text(
    searchshop: Bast, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Important 5: a user edits a record after the reindex read it and before it wrote the entry. The edit waits
    for the reindex's chunk (the records are locked, on SQLite the database's write lock is held, while the chunk
    is read and written), so its own entry, from the new text, is the one left."""
    import asyncio

    import bast.search.reindex as reindexing

    acme = await make_org("acme")
    contract = await make_contract(acme, "Original wording")
    edits: list[asyncio.Task[None]] = []
    entry_values = reindexing.entry_values

    async def edit() -> None:
        async with context(actor=SYSTEM, org=acme):
            record = await shop().Contract.query().where(id=contract).first()
            assert record is not None
            record.title = "Revised wording"
            await record.save()

    def editing_meanwhile(record: Any, spec: Any, dialect: str) -> Any:
        if not edits:  # the reindex has read the record: the user edits it now
            edits.append(asyncio.get_running_loop().create_task(edit()))
        return entry_values(record, spec, dialect)

    async def reindex_slowly() -> None:
        async def pause_then(*args: Any) -> Any:
            await asyncio.sleep(0.3)  # time for the edit to commit, were nothing holding it back
            return await replace(*args)

        replace = reindexing.replace_entries
        monkeypatch.setattr(reindexing, "replace_entries", pause_then)
        await reindex("Contract")

    monkeypatch.setattr(reindexing, "entry_values", editing_meanwhile)
    await reindex_slowly()
    await asyncio.wait_for(edits[0], timeout=30)
    assert await found(acme, "revised") == [contract]
    assert await found(acme, "original") == []


@pytest.fixture
async def jobshop(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    """The searchshop app with `jobs` on the memory queue, its tables and the search tables."""
    sys.modules.pop(SEARCHSHOP, None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/reindex.db"
    settings = Settings(_env_file=None, database_url=url, app_key=SECRET, queue_driver="memory")  # pyright: ignore[reportCallIssue]
    app = Bast(modules=[SEARCHSHOP], features=(*ALL_FEATURES, "jobs", "search"), settings=settings)
    engine = app.database.engine
    try:
        async with engine.connect() as conn:
            await conn.run_sync(registry.metadata.create_all)
            await create_search_tables(conn, "english")
            await conn.commit()
        yield app
    finally:
        async with engine.connect() as conn:
            await drop_search_tables(conn)
            await conn.run_sync(registry.metadata.drop_all)
            await conn.commit()
        await engine.dispose()
        bast_db.reset()


async def test_reindex_as_job(jobshop: Bast) -> None:
    acme, globex = await make_org("acme"), await make_org("globex")
    first = await make_contract(acme, "Late fee schedule")
    second = await make_contract(globex, "Late fee waiver")
    await wipe_entries(jobshop)

    job_id = await queue_reindex("Contract", None)
    assert await run_pending(queues=("search",)) == 1

    status = await jobs_runtime().driver.get_status(job_id)
    assert status is not None
    assert (status.state, status.done, status.total) == ("succeeded", 2, 2)
    assert await found(acme, "late fee") == [first]
    assert await found(globex, "late fee") == [second]
    assert "fingerprint:Contract" in await stored_state(jobshop)


async def test_a_retried_reindex_job_skips_nothing_when_records_go_between_attempts(
    jobshop: Bast, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Important 2: the job's first chunk commits, its second fails, and a record before the checkpoint is deleted
    before the retry. The retry still rebuilds every record after the checkpoint (it resumes over the ids the
    dispatch fixed, not over the records left), and only then is the fingerprint saved."""
    import bast.search.reindex as reindexing

    acme = await make_org("acme")
    first = await make_contract(acme, "Late fee one")
    second = await make_contract(acme, "Late fee two")
    third = await make_contract(acme, "Late fee three")
    await wipe_entries(jobshop)

    calls = 0
    rebuild = reindexing.rebuild

    async def failing_once(ctx: Any, batch: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:  # after the first chunk committed: the first record goes, behind Bast's back
            async with jobshop.database.engine.begin() as conn:
                table = shop().Contract.__table__
                await conn.execute(delete(table).where(table.c.id == first))
            raise RuntimeError("the worker restarted")
        return await rebuild(ctx, batch)

    monkeypatch.setattr(reindexing, "CHUNK", 1)
    monkeypatch.setattr(reindexing, "rebuild", failing_once)
    monkeypatch.setattr(ReindexSearch, "backoff", 0.0)
    job_id = await reindexing.queue_reindex("Contract", None)
    assert await run_pending(queues=("search",)) == 2

    status = await jobs_runtime().driver.get_status(job_id)
    assert status is not None
    assert (status.state, status.attempts) == ("succeeded", 2)
    assert sorted(await found(acme, "late fee")) == sorted([second, third])
    assert "fingerprint:Contract" in await stored_state(jobshop)


async def test_a_one_organization_reindex_costs_its_own_records_not_the_id_span(
    jobshop: Bast, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N2: another organization's 2,000 contracts, and one at an id far past the rest, cost a one-organization
    reindex nothing: it reads its own records a keyset chunk at a time, so its statements grow with them alone."""
    from datetime import UTC, datetime

    from sqlalchemy import event

    import bast.search.reindex as reindexing

    acme, globex = await make_org("acme"), await make_org("globex")
    ours = [await make_contract(acme, f"Late fee {n}") for n in range(5)]
    theirs = await make_contract(globex, "Late fee theirs")
    table = shop().Contract.__table__
    async with context(actor=SYSTEM, org=globex):
        customer = (await shop().Customer.query().get())[0].id
    now = datetime.now(UTC)
    row = {"status": "open", "customer_id": customer, "organization_id": globex, "created_at": now, "updated_at": now}
    async with jobshop.database.engine.begin() as conn:
        await conn.execute(insert(table), [{**row, "title": f"Other {n}"} for n in range(2_000)])
        await conn.execute(insert(table).values(id=200_000 + theirs, title="Far away", **row))
    await wipe_entries(jobshop)

    statements: list[str] = []

    def count(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append(statement)

    monkeypatch.setattr(reindexing, "CHUNK", 2)
    job_id = await queue_reindex("Contract", acme)
    event.listen(jobshop.database.engine.sync_engine, "before_cursor_execute", count)
    try:
        assert await run_pending(queues=("search",)) == 1
    finally:
        event.remove(jobshop.database.engine.sync_engine, "before_cursor_execute", count)

    status = await jobs_runtime().driver.get_status(job_id)
    assert status is not None
    assert (status.state, status.done, status.total) == ("succeeded", 5, 5)
    assert sorted(await found(acme, "late fee")) == sorted(ours)
    assert len(statements) < 60, len(statements)  # 3 chunks of 2 records; a walk of the id span is thousands


async def test_reindex_job_is_system_only(jobshop: Bast) -> None:
    job_id = await ReindexSearch.dispatch(actor=CLERK, model="Contract", bounds={})
    assert await run_pending(queues=("search",)) == 1
    status = await jobs_runtime().driver.get_status(job_id)
    assert status is not None
    assert status.state == "denied"
    with pytest.raises(PolicyDenied):
        await policies.check("search.reindex", CLERK, None)
    await policies.check("search.reindex", system("search:reindex"), None)


def test_reindex_job_is_imported_only_with_jobs() -> None:
    code = (
        "import sys\n"
        "from bast import Bast, Settings\n"
        "Bast(features=['database', 'search'], settings=Settings(database_url='sqlite+aiosqlite://'))\n"
        "assert 'bast.search.reindex' not in sys.modules\n"
        "Bast(features=['database', 'jobs', 'search'], settings=Settings(database_url='sqlite+aiosqlite://', queue_driver='memory'))\n"
        "assert 'bast.search.reindex' in sys.modules\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


async def test_reindex_on_the_memory_backend(tmp_path: Path, fresh_process: None) -> None:
    sys.modules.pop("tests.apps.searchmemory", None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/memory.db"
    settings = Settings(_env_file=None, database_url=url, app_key=SECRET, search_backend="memory")  # pyright: ignore[reportCallIssue]
    app = Bast(modules=["tests.apps.searchmemory"], features=(*ALL_FEATURES, "search"), settings=settings)
    import tests.apps.searchmemory as notes

    try:
        async with app.database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        org = await make_org("acme")
        async with context(actor=SYSTEM, org=org):
            note = notes.Note(title="Late fee schedule")
            await note.save()
        driver: Any = runtime().driver
        await driver.clear("Note", org)
        async with context(actor=SYSTEM, org=org):
            assert (await notes.Note.search("late fee")).hits == []
        assert (await reindex())[-1] == "Reindexed 1 record"
        async with context(actor=SYSTEM, org=org):
            assert [hit.record.id for hit in (await notes.Note.search("late fee")).hits] == [note.id]
    finally:
        async with app.database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await app.database.engine.dispose()
        bast_db.reset()


async def start(app: Bast) -> None:
    """Run the app's startup checks (its lifespans) once."""
    for lifespan in get_hooks().lifespans:
        async with lifespan():
            pass


async def test_changed_declaration_warns_at_startup(searchshop: Bast, caplog: pytest.LogCaptureFixture) -> None:
    await reindex()  # stores every searchable model's fingerprint
    caplog.set_level(logging.WARNING)
    await start(searchshop)
    assert not [r for r in caplog.records if "search:reindex" in r.getMessage()]

    async with searchshop.database.engine.begin() as conn:
        await conn.execute(state.update().where(state.c.key == "fingerprint:Contract").values(value="0123456789abcdef"))
    await start(searchshop)
    warnings = [r.getMessage() for r in caplog.records if "search declaration changed" in r.getMessage()]
    assert warnings == ["Contract's search declaration changed: run 'panther search:reindex Contract'"]

    caplog.clear()
    await reindex("Contract")
    await start(searchshop)
    assert not [r for r in caplog.records if "search:reindex" in r.getMessage()]


async def test_a_model_never_indexed_warns_at_startup(searchshop: Bast, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    await start(searchshop)
    warnings = sorted(r.getMessage() for r in caplog.records if "search:reindex" in r.getMessage())
    assert warnings == [
        "Article has never been indexed: run 'panther search:reindex Article'",
        "Contract has never been indexed: run 'panther search:reindex Contract'",
    ]


async def test_missing_tables_refuse_startup(tmp_path: Path, fresh_process: None) -> None:
    """A database of its own (a SQLite file), so it surely has no search tables."""
    url = f"sqlite+aiosqlite:///{tmp_path}/bare.db"
    app = Bast(features=["database", "search"], settings=Settings(_env_file=None, database_url=url))  # pyright: ignore[reportCallIssue]
    try:
        with pytest.raises(ConfigurationError) as raised:
            await start(app)
        assert str(raised.value) == (
            "The search tables are missing: run 'panther search:migration' then 'panther migration:run'"
        )
    finally:
        await app.database.engine.dispose()
        bast_db.reset()


async def test_an_unreachable_database_does_not_stop_startup(
    fresh_process: None, caplog: pytest.LogCaptureFixture
) -> None:
    """As on every other startup check: the search checks are skipped, with a warning, when the database cannot be
    reached."""
    url = "postgresql+asyncpg://nobody:nothing@127.0.0.1:1/bast_test"
    app = Bast(features=["database", "search"], settings=Settings(_env_file=None, database_url=url))  # pyright: ignore[reportCallIssue]
    try:
        caplog.set_level(logging.WARNING)
        await start(app)
        assert any("Could not connect to the database at start-up" in r.getMessage() for r in caplog.records)
    finally:
        await app.database.engine.dispose()
        bast_db.reset()


@pytest.fixture
async def memory_jobs(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    """The searchmemory app on the `memory` search backend, with `jobs` on the memory queue."""
    sys.modules.pop("tests.apps.searchmemory", None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/memoryjobs.db"
    settings = Settings(_env_file=None, database_url=url, app_key=SECRET, search_backend="memory", queue_driver="memory")  # pyright: ignore[reportCallIssue]
    app = Bast(modules=["tests.apps.searchmemory"], features=(*ALL_FEATURES, "jobs", "search"), settings=settings)
    try:
        async with app.database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield app
    finally:
        async with app.database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await app.database.engine.dispose()
        bast_db.reset()


async def memory_titles(org: int, q: str) -> list[str]:
    import tests.apps.searchmemory as notes

    async with context(actor=SYSTEM, org=org):
        return sorted(hit.record.title for hit in (await notes.Note.search(q)).hits)


async def test_a_retried_reindex_job_on_an_external_backend_loses_nothing(
    memory_jobs: Bast, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second chunk fails once; the retry resumes after the first, committed one, which stays indexed."""
    import bast.search.reindex as reindexing
    import tests.apps.searchmemory as notes

    org = await make_org("acme")
    async with context(actor=SYSTEM, org=org):
        for n in range(3):
            await notes.Note(title=f"late fee {n}").save()
    assert len(await memory_titles(org, "late fee")) == 3

    calls = 0
    rebuild = reindexing.rebuild

    async def failing_once(ctx: Any, batch: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("the index went away")
        return await rebuild(ctx, batch)

    monkeypatch.setattr(reindexing, "CHUNK", 1)
    monkeypatch.setattr(reindexing, "rebuild", failing_once)
    monkeypatch.setattr(ReindexSearch, "backoff", 0.0)
    job_id = await reindexing.queue_reindex("Note", None)
    assert await run_pending(queues=("search",)) == 2

    status = await jobs_runtime().driver.get_status(job_id)
    assert status is not None
    assert (status.state, status.attempts, status.done, status.total) == ("succeeded", 2, 3, 3)
    assert await memory_titles(org, "late fee") == ["late fee 0", "late fee 1", "late fee 2"]


async def test_reindex_on_an_external_backend_removes_an_emptied_record(memory_jobs: Bast) -> None:
    import tests.apps.searchmemory as notes

    org = await make_org("acme")
    async with context(actor=SYSTEM, org=org):
        kept, emptied = notes.Note(title="late fee kept"), notes.Note(title="late fee emptied")
        await kept.save()
        await emptied.save()
    async with memory_jobs.database.engine.begin() as conn:  # raw SQL the indexer never saw
        table = notes.Note.__table__
        await conn.execute(table.update().where(table.c.id == emptied.id).values(title=" "))
    await reindex("Note")
    assert await memory_titles(org, "late fee") == ["late fee kept"]
    driver: Any = runtime().driver
    assert await driver.query("Note", parse_terms("emptied"), org, {}, 10, 0) == []


def orphan(org: int, record_id: int = 9_999) -> Any:
    """An entry the memory index holds for a record that does not exist."""
    from bast.search.drivers import Entry

    return Entry(model="Note", record_id=record_id, organization_id=org, texts=("late fee orphan", None, None, None))


async def candidates(org: int, q: str) -> list[int]:
    driver: Any = runtime().driver
    return sorted(candidate.record_id for candidate in await driver.query("Note", parse_terms(q), org, {}, 50, 0))


async def delete_behind_bast(app: Bast, record_id: int) -> None:
    """Delete a note by raw SQL: the memory index keeps its entry."""
    import tests.apps.searchmemory as notes

    async with app.database.engine.begin() as conn:
        table = notes.Note.__table__
        await conn.execute(delete(table).where(table.c.id == record_id))


async def test_an_inline_reindex_on_an_external_backend_clears_what_it_holds(memory_jobs: Bast) -> None:
    """R14: an external index has no list of what it holds, so the reindex empties each model's partition (through
    the last id it rebuilds) before rebuilding it: the entry of a record deleted by raw SQL goes away."""
    import tests.apps.searchmemory as notes

    org = await make_org("acme")
    async with context(actor=SYSTEM, org=org):
        gone, kept = notes.Note(title="late fee gone"), notes.Note(title="late fee kept")
        await gone.save()
        await kept.save()
    await delete_behind_bast(memory_jobs, gone.id)
    assert await candidates(org, "late fee") == [gone.id, kept.id]
    await reindex("Note")
    assert await candidates(org, "late fee") == [kept.id]


async def test_a_reindex_job_clears_on_its_first_delivery_only(memory_jobs: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    """R14 for the job: the first delivery (no committed checkpoint) clears the index through the last id read at
    dispatch; the retry, resuming after a committed chunk, does not, or it would drop what that chunk rebuilt. The
    entry of a record deleted by raw SQL is gone either way."""
    import bast.search.reindex as reindexing
    import tests.apps.searchmemory as notes

    org = await make_org("acme")
    made: list[int] = []
    async with context(actor=SYSTEM, org=org):
        for n in range(4):
            note = notes.Note(title=f"late fee {n}")
            await note.save()
            made.append(note.id)
    await delete_behind_bast(memory_jobs, made[0])
    driver: Any = runtime().driver
    cleared: list[tuple[str, int | None, int | None]] = []
    clear = driver.clear

    async def counting(model: str, organization_id: int | None, *, through_id: int | None = None) -> None:
        cleared.append((model, organization_id, through_id))
        await clear(model, organization_id, through_id=through_id)

    calls = 0
    rebuild = reindexing.rebuild

    async def failing_once(ctx: Any, batch: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("the index went away")
        return await rebuild(ctx, batch)

    monkeypatch.setattr(driver, "clear", counting)
    monkeypatch.setattr(reindexing, "CHUNK", 1)
    monkeypatch.setattr(reindexing, "rebuild", failing_once)
    monkeypatch.setattr(ReindexSearch, "backoff", 0.0)
    await reindexing.queue_reindex("Note", None)
    assert await run_pending(queues=("search",)) == 2
    assert cleared == [("Note", org, made[-1])]
    assert await candidates(org, "late fee") == made[1:]


async def test_a_record_created_after_the_dispatch_survives_the_clear(memory_jobs: Bast) -> None:
    """N1: a record saved after the reindex was queued (indexed by its own save) has an id past the dispatch's
    bound, so the first chunk's clear leaves it, and it is still found afterwards."""
    import tests.apps.searchmemory as notes

    org = await make_org("acme")
    async with context(actor=SYSTEM, org=org):
        old = notes.Note(title="late fee old")
        await old.save()
    await queue_reindex("Note", None)
    async with context(actor=SYSTEM, org=org):  # while the job waits in the queue
        new = notes.Note(title="late fee new")
        await new.save()
    assert await run_pending(queues=("search",)) == 1
    assert await candidates(org, "late fee") == [old.id, new.id]
    assert await memory_titles(org, "late fee") == ["late fee new", "late fee old"]


async def test_a_reindex_job_clears_a_model_whose_records_were_all_deleted_behind_bast(memory_jobs: Bast) -> None:
    """R14 with no record left: every note deleted by raw SQL. The job's clear bound is the highest id the index
    held at dispatch, so their entries go."""
    import tests.apps.searchmemory as notes

    org = await make_org("acme")
    made: list[int] = []
    async with context(actor=SYSTEM, org=org):
        for n in range(2):
            note = notes.Note(title=f"late fee {n}")
            await note.save()
            made.append(note.id)
    for record_id in made:
        await delete_behind_bast(memory_jobs, record_id)
    await queue_reindex("Note", None)
    assert await run_pending(queues=("search",)) == 1
    assert await candidates(org, "late fee") == []


async def test_a_reindex_job_clears_the_newest_records_deleted_behind_bast(memory_jobs: Bast) -> None:
    """R14 past the last live record: the newest notes deleted by raw SQL have ids above every record left, and
    their entries go too."""
    import tests.apps.searchmemory as notes

    org = await make_org("acme")
    made: list[int] = []
    async with context(actor=SYSTEM, org=org):
        for n in range(3):
            note = notes.Note(title=f"late fee {n}")
            await note.save()
            made.append(note.id)
    for record_id in made[1:]:
        await delete_behind_bast(memory_jobs, record_id)
    await queue_reindex("Note", None)
    assert await run_pending(queues=("search",)) == 1
    assert await candidates(org, "late fee") == made[:1]


async def test_a_reindex_job_queued_without_clear_bounds_clears_through_its_last_record(memory_jobs: Bast) -> None:
    """A job queued before clear bounds travelled with it (inputs with `bounds` only) clears through each model's
    last record id, as it did then: a middle note deleted by raw SQL still goes."""
    import bast.search.reindex as reindexing
    import tests.apps.searchmemory as notes

    org = await make_org("acme")
    made: list[int] = []
    async with context(actor=SYSTEM, org=org):
        for n in range(3):
            note = notes.Note(title=f"late fee {n}")
            await note.save()
            made.append(note.id)
    await delete_behind_bast(memory_jobs, made[1])
    await ReindexSearch.dispatch(
        actor=system(reindexing.ACTOR), model="Note", organization_id=None, bounds={"Note": (made[0], made[2])}
    )
    assert await run_pending(queues=("search",)) == 1
    assert await candidates(org, "late fee") == [made[0], made[2]]


@pytest.mark.parametrize("how", ["job", "inline"])
async def test_a_record_saved_while_the_bounds_are_read_is_still_found(
    memory_jobs: Bast, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """N4: a note saved (committed and indexed) while the reindex reads what the index holds is either above both
    numbers read or at most the last record id read after them, so it is rebuilt or left, never cleared and lost."""
    import tests.apps.searchmemory as notes

    org = await make_org("acme")
    async with context(actor=SYSTEM, org=org):
        old = notes.Note(title="late fee old")
        await old.save()
    driver: Any = runtime().driver
    highest_id = driver.highest_id
    saved: list[int] = []

    async def saving_one_meanwhile(model: str, organization_id: int | None) -> int | None:
        if not saved:
            async with context(actor=SYSTEM, org=org):
                note = notes.Note(title="late fee meanwhile")
                await note.save()
            saved.append(note.id)
        return await highest_id(model, organization_id)

    monkeypatch.setattr(driver, "highest_id", saving_one_meanwhile)
    if how == "job":
        await queue_reindex("Note", None)
        assert await run_pending(queues=("search",)) == 1
    else:
        await reindex("Note")
    assert saved
    assert await candidates(org, "late fee") == [old.id, saved[0]]
    assert await memory_titles(org, "late fee") == ["late fee meanwhile", "late fee old"]


async def test_removing_orphans_takes_exactly_the_entries_without_a_record_in_their_organization(
    searchshop: Bast,
) -> None:
    """`remove_orphans` deletes an organization's entries whose record is gone, or belongs to another organization,
    and nothing else; for a global model, the entries whose record is gone. It is a correlated `NOT EXISTS` on the
    record's id (and organization), never a `NOT IN` over every id of the table, which PostgreSQL re-reads per
    entry once the ids outgrow `work_mem`."""
    from bast.search.indexing import remove_orphans

    acme, globex = await make_org("acme"), await make_org("globex")
    kept = await make_contract(acme, "Late fee schedule")
    theirs = await make_contract(globex, "Late fee waiver")
    article = await make_article("Late fee guide")
    async with searchshop.database.engine.begin() as conn:
        await conn.execute(delete(entries).where(entries.c.record_id == theirs, entries.c.model == "Contract"))
        for record_id in (9_999, theirs):  # gone; and another organization's record
            await conn.execute(insert(entries).values(model="Contract", record_id=record_id, organization_id=acme, text_1="x"))
        await conn.execute(insert(entries).values(model="Contract", record_id=9_998, organization_id=globex, text_1="x"))
        await conn.execute(insert(entries).values(model="Article", record_id=9_997, organization_id=None, text_1="x"))

    statements: list[str] = []
    async with context(actor=SYSTEM, org=None) as ctx:
        from sqlalchemy import event

        sync = searchshop.database.engine.sync_engine

        def seen(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
            statements.append(statement)

        event.listen(sync, "before_cursor_execute", seen)
        try:
            await remove_orphans(ctx.session, shop().Contract, acme)
            await remove_orphans(ctx.session, shop().Article, None)
        finally:
            event.remove(sync, "before_cursor_execute", seen)

    async with searchshop.database.engine.connect() as conn:
        left = sorted((row.model, row.record_id, row.organization_id) for row in await conn.execute(select(entries)))
    assert left == sorted([("Contract", kept, acme), ("Contract", 9_998, globex), ("Article", article, None)])
    deletes = [s.upper() for s in statements if s.lstrip().upper().startswith("DELETE")]
    assert len(deletes) == 2
    assert all(re.search(r"NOT \(?EXISTS", s) and " IN (" not in s for s in deletes)


async def test_an_external_reindex_never_calls_the_driver_with_nothing_to_do(
    memory_jobs: Bast, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each chunk's driver calls are made while its records are locked: a chunk with nothing to remove (or to
    index) makes no call for it, rather than a round trip under the locks."""
    import tests.apps.searchmemory as notes

    org = await make_org("acme")
    async with context(actor=SYSTEM, org=org):
        for n in range(3):
            await notes.Note(title=f"late fee {n}").save()
    driver: Any = runtime().driver
    calls: list[tuple[str, int]] = []
    index, remove = driver.index, driver.remove

    async def counted_index(batch: Any) -> None:
        calls.append(("index", len(batch)))
        await index(batch)

    async def counted_remove(keys: Any) -> None:
        calls.append(("remove", len(keys)))
        await remove(keys)

    monkeypatch.setattr(driver, "index", counted_index)
    monkeypatch.setattr(driver, "remove", counted_remove)
    await reindex("Note")
    assert calls == [("index", 3)]
    assert await memory_titles(org, "late fee") == ["late fee 0", "late fee 1", "late fee 2"]


async def test_a_reindex_writes_a_chunk_in_a_few_statements_not_one_per_record(searchshop: Bast) -> None:
    """A chunk's entries are replaced with a constant number of statements on every database: on MySQL and
    MariaDB the entry ids are read, deleted by primary key and the chunk inserted in one batch (an update per
    record cost 1,517 statements for 1,500 records)."""
    from sqlalchemy import event

    org = await make_org("acme")
    for n in range(30):
        await make_contract(org, f"Lease {n}")
    async with searchshop.database.engine.begin() as conn:  # a few records with no entry yet
        await conn.execute(delete(entries).where(entries.c.record_id.in_([3, 7])))
    statements: list[str] = []

    def seen(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if "search_entries" in statement:
            statements.append(statement)

    sync = searchshop.database.engine.sync_engine
    event.listen(sync, "before_cursor_execute", seen)
    try:
        await reindex("Contract")
    finally:
        event.remove(sync, "before_cursor_execute", seen)
    assert await found(org, "lease") and await entry_count(searchshop, model="Contract") == 30
    assert len(statements) <= 12, statements
