"""`panther search:migration` and `panther search:reindex` in a project directory (`config/app.py`, its own
searchable model, an app module), on the test database (SQLite file, or `TEST_DATABASE_URL`).

The revision `search:migration` writes creates the search tables and each database's full-text DDL, imports nothing
from Bast, and is undone by `migration:rollback`; written twice it is refused, unless the language changes."""

import asyncio
import importlib
import importlib.util
import io
import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from click.testing import CliRunner, Result
from sqlalchemy import Connection, MetaData, inspect, pool, text
from sqlalchemy.ext.asyncio import create_async_engine

from bast import cli
from bast.database import engine as bast_db
from bast.search.reindex import ReindexSearch  # registers the job before any app (or registry snapshot) is built
from bast.search.sql import ddl, language_ddl

PROJECT_MODULES = ("smapp", "smmodels", "config", "config.app", "config.search")
DIALECTS = ("postgresql", "mysql", "mariadb", "mssql", "sqlite")

MODELS_SOURCE = """
from bast import Model


class Note(Model):
    title: str
    body: str | None = None

    class Meta:
        search = {"text": {"title": 2, "body": 1}}
"""

APP_SOURCE = """
from bast import Bast, Settings

app = Bast(modules=["smmodels"], settings=Settings())
"""


def _purge() -> None:
    for name in PROJECT_MODULES:
        sys.modules.pop(name, None)


def _fresh_app_modules() -> None:
    """Forget the app and its config, so the next command builds the app afresh (the models stay imported: a model
    is declared once)."""
    for name in PROJECT_MODULES:
        if name != "smmodels":
            sys.modules.pop(name, None)


def _empty_database(url: str) -> None:
    """Drop every table, and on SQL Server the full-text index and catalog first: outside any transaction, which SQL
    Server's full-text DDL refuses (error 574)."""

    async def drop_full_text() -> None:
        engine = create_async_engine(url, poolclass=pool.NullPool)
        try:
            async with engine.connect() as conn:
                if conn.dialect.name != "mssql":
                    return
                autocommit = await conn.execution_options(isolation_level="AUTOCOMMIT")
                for statement in ddl("mssql", "english").drop:
                    await autocommit.execute(text(statement))
        finally:
            await engine.dispose()

    asyncio.run(drop_full_text())
    _in_database(url, _drop_everything)


def _in_database[T](url: str, work: Callable[[Connection], T]) -> T:
    async def go() -> T:
        engine = create_async_engine(url, poolclass=pool.NullPool)
        try:
            async with engine.begin() as conn:
                return await conn.run_sync(work)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _drop_everything(conn: Connection) -> None:
    if conn.dialect.name == "sqlite":  # FTS5's shadow tables go with their virtual table
        conn.execute(text("DROP TABLE IF EXISTS search_entries_fts"))
    metadata = MetaData()
    metadata.reflect(conn)
    metadata.drop_all(conn)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> Iterator[Path]:
    """A project with features ["database", "search"], a searchable `Note` and an empty database."""
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/search.db"
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text("features = ['database', 'search']\n")
    (tmp_path / "smmodels.py").write_text(MODELS_SOURCE)
    (tmp_path / "smapp.py").write_text(APP_SOURCE)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", "search-cli-tests-secret-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "smapp:app")
    monkeypatch.delenv("SEARCH_BACKEND", raising=False)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    monkeypatch.setattr(sys, "dont_write_bytecode", True)  # config files are rewritten within a second
    _purge()
    _empty_database(url)
    try:
        yield tmp_path
    finally:
        _purge()
        bast_db.reset()
        _empty_database(url)


def invoke(*args: str) -> Result:
    _fresh_app_modules()
    return CliRunner().invoke(cli.main, list(args))


def ok(*args: str) -> Result:
    result = invoke(*args)
    assert result.exit_code == 0, result.output
    return result


def _url() -> str:
    return os.environ["DATABASE_URL"]


def _tables() -> set[str]:
    return _in_database(_url(), lambda conn: set(inspect(conn).get_table_names()))


def _dialect() -> str:
    return _in_database(_url(), lambda conn: conn.dialect.name)


def _revisions(project: Path) -> list[Path]:
    return sorted((project / "migrations" / "versions").glob("*.py"))


def _search_revision(project: Path) -> Path:
    [written] = [path for path in _revisions(project) if path.name.endswith("_search_tables.py")]
    return written


def _load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"revision_{path.stem}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _app() -> Any:
    _fresh_app_modules()
    return importlib.import_module("smapp").app


def _run(work: Callable[[Any], Any]) -> Any:
    """Run `work(Note)` against the project's app, in a system context."""
    from bast._context import context, current_context, system
    from bast.testing.search import wait_for_full_text

    async def go() -> Any:
        app = _app()
        try:
            note = importlib.import_module("smmodels").Note
            async with context(actor=system("test"), org=None):
                await wait_for_full_text(current_context().session)
                return await work(note)
        finally:
            await app.database.engine.dispose()
            bast_db.reset()

    return asyncio.run(go())


def _save(title: str) -> None:
    async def save(note: Any) -> None:
        await note(title=title).save()

    _run(save)


def _titles(q: str) -> list[str]:
    async def search(note: Any) -> list[str]:
        return [hit.record.title for hit in (await note.search(q)).hits]

    return _run(search)


def _set_language(project: Path, language: str) -> None:
    (project / "config" / "search.py").write_text(f"language = {language!r}\n")


def _migrated(project: Path) -> Result:
    ok("migration:create", "-m", "notes")
    written = ok("search:migration")
    ok("migration:run")
    return written


def test_migration_writes_revision(project: Path) -> None:
    ok("migration:create", "-m", "notes")
    result = ok("search:migration")
    path = _search_revision(project)
    assert f"Created {path.relative_to(project)}" in result.output
    assert "panther migration:run" in result.output
    assert "panther search:reindex" in result.output
    source = path.read_text()
    for dialect in DIALECTS:
        assert f"{dialect!r}: {{" in source, dialect
    assert "autocommit_block()" in source
    assert "from bast" not in source and "import bast" not in source
    module = _load(path)
    assert (module.SEARCH_MIGRATION, module.SEARCH_LANGUAGE) == ("tables", "english")
    for dialect in DIALECTS:  # the statements are ddl()'s, written as literals
        plan = ddl(dialect, "english")
        assert module.DDL[dialect] == {
            "transactional": plan.transactional,
            "outside_transaction": plan.outside_transaction,
            "drop": plan.drop,
        }


def test_migration_warns_on_non_transactional_ddl(project: Path) -> None:
    ok("migration:create", "-m", "notes")
    result = ok("search:migration")
    warned = _dialect() in ("mysql", "mariadb")
    assert result.output.count("Alembic cannot roll them back") == (1 if warned else 0), result.output


def test_migration_runs_on_test_database(project: Path) -> None:
    _migrated(project)
    assert {"search_entries", "search_state"} <= _tables()
    _save("Late fee schedule")
    assert _titles("late fee") == ["Late fee schedule"]
    assert "No changes detected" in ok("migration:create", "-m", "nothing").output  # autogenerate ignores them

    ok("migration:rollback")
    remaining = _tables()
    assert not {"search_entries", "search_state", "search_entries_fts"} & remaining
    assert "notes" in remaining


def test_migration_twice_refused(project: Path) -> None:
    ok("migration:create", "-m", "notes")
    ok("search:migration")
    before = _revisions(project)
    refused = invoke("search:migration")
    assert refused.exit_code == 1, refused.output
    assert "The search tables' migration exists already" in refused.output
    assert "--language" in refused.output
    assert _revisions(project) == before


def test_migration_with_another_language_rebuilds_the_full_text_only(project: Path) -> None:
    _migrated(project)
    _save("Running late")
    before = _revisions(project)
    _set_language(project, "simple")
    result = ok("search:migration")  # the language of config/search.py
    [written] = [path for path in _revisions(project) if path not in before]
    assert written.name.endswith("_search_language_simple.py")
    assert f"Created {written.relative_to(project)}" in result.output
    module = _load(written)
    assert (module.SEARCH_MIGRATION, module.SEARCH_LANGUAGE, module.PREVIOUS_LANGUAGE) == ("language", "simple", "english")
    assert "create_table" not in written.read_text()
    for dialect in DIALECTS:
        plan = language_ddl(dialect, "simple")
        assert module.DDL[dialect] == {"transactional": plan.transactional, "outside_transaction": plan.outside_transaction}
    refused = invoke("search:migration", "--language", "simple")
    assert refused.exit_code == 1 and "exists already" in refused.output

    ok("migration:run")
    assert _titles("running") == ["Running late"]  # the entry is kept, indexed in the new language
    if _dialect() in ("postgresql", "sqlite"):  # the databases that stem English
        assert _titles("run") == []
    ok("migration:rollback")
    _set_language(project, "english")
    assert _titles("running") == ["Running late"]
    if _dialect() in ("postgresql", "sqlite"):
        assert _titles("run") == ["Running late"]


def test_migration_refuses_an_unknown_language(project: Path) -> None:
    ok("migration:create", "-m", "notes")
    result = invoke("search:migration", "--language", "klingon")
    assert result.exit_code == 2
    assert "'klingon'" in result.output


def test_migration_needs_search(project: Path) -> None:
    (project / "config" / "app.py").write_text("features = ['database']\n")
    result = invoke("search:migration")
    assert result.exit_code == 2
    assert "This command needs the 'search' feature" in result.output


@pytest.mark.parametrize("dialect", DIALECTS)
def test_migration_renders_on_every_database(project: Path, dialect: str) -> None:
    """Offline (`--sql`), the revision compiles on each database, SQL Server's included: its full-text DDL runs in
    an autocommit block, after the tables commit."""
    ok("migration:create", "-m", "notes")
    ok("search:migration")
    module = _load(_search_revision(project))
    for step in ("upgrade", "downgrade"):
        buffer = io.StringIO()
        context = MigrationContext.configure(dialect_name=dialect, opts={"as_sql": True, "output_buffer": buffer})
        with Operations.context(context):
            getattr(module, step)()
        sql = buffer.getvalue()
        if step == "upgrade":
            assert "CREATE TABLE search_entries" in sql and "CREATE TABLE search_state" in sql
            for statement in [*ddl(dialect, "english").transactional, *ddl(dialect, "english").outside_transaction]:
                assert statement in sql
        else:
            assert "DROP TABLE search_entries" in sql
        if dialect == "mssql" and step == "upgrade":
            tables_end = sql.index("CREATE TABLE search_state")
            assert sql.index("COMMIT", tables_end) < sql.index("CREATE FULLTEXT INDEX")
            assert "NVARCHAR(max)" in sql


def test_reindex_command_rebuilds(project: Path) -> None:
    _migrated(project)
    _save("Late fee schedule")
    _in_database(_url(), lambda conn: conn.execute(text("DELETE FROM search_entries")))
    assert _titles("late fee") == []
    result = ok("search:reindex")
    assert "Note: 1 record" in result.output
    assert "Reindexed 1 record" in result.output
    assert _titles("late fee") == ["Late fee schedule"]
    assert ok("search:reindex", "Note").exit_code == 0


def test_reindex_command_refuses_an_unknown_model(project: Path) -> None:
    _migrated(project)
    result = invoke("search:reindex", "Nope")
    assert result.exit_code == 2
    assert "Nope is not a searchable model; searchable models: Note" in result.output


def test_reindex_command_queues_the_job_with_jobs_on_redis(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With `jobs` on Redis the command queues `search.reindex` (as the system actor, on the `search` queue) and
    names it; a worker runs it. The Redis driver is stubbed: nothing connects."""
    from bast.jobs.drivers.redis import RedisDriver
    from bast.jobs.envelope import Envelope

    _migrated(project)
    _save("Late fee schedule")
    _save("Late fee waiver")
    (project / "config" / "app.py").write_text("features = ['database', 'jobs', 'search']\n")
    monkeypatch.setenv("QUEUE_DRIVER", "redis")
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    pushed: list[Envelope] = []

    async def push(self: RedisDriver, envelope: Envelope, *, status: object = None) -> bool:
        pushed.append(envelope)
        return True

    async def reachable() -> None:
        pass

    monkeypatch.setattr(RedisDriver, "push", push)
    monkeypatch.setattr(cli, "_check_queue", reachable)
    result = ok("search:reindex", "Note")
    [envelope] = pushed
    assert (envelope.name, envelope.queue) == (ReindexSearch.name, "search")
    # The ids to rebuild are fixed now, so a retry that resumes skips nothing if records go meanwhile.
    [(first, last)] = envelope.inputs["bounds"].values()
    # On the database backend there is no external index to clear, so no clear bounds travel.
    assert envelope.inputs == {
        "bounds": {"Note": [first, last]},
        "model": "Note",
        "organization_id": None,
        "through": {},
    }
    assert last == first + 1
    assert (envelope.actor.type, envelope.actor.id) == ("system", "search:reindex")
    assert f"Queued search.reindex {envelope.job_id}" in result.output
    assert "panther worker --queue search" in result.output
