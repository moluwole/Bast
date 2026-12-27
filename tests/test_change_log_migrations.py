"""The change log's table in `migration:create` and `migration:run` (17tnw2bu95x, item 5): an app with the `audit`
feature gets `bast_changes` and both append-only triggers from autogenerate; once migrated, a raw UPDATE or DELETE of
an entry is refused and an INSERT is not; a rollback and a second run work; a second autogenerate is empty. On the
test database (SQLite file, or `TEST_DATABASE_URL`)."""

import asyncio
import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from sqlalchemy import Connection, MetaData, pool, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

import bast.change_log  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registered at collection, before `fresh_process` snapshots the registry
from bast import cli
from bast.database import engine as bast_db

PROJECT_MODULES = ("clapp", "config", "config.app")
APP = """
from bast import Bast, Settings

app = Bast(settings=Settings())
"""
INSERT = (
    "INSERT INTO bast_changes (action, target_type, target_id, organization_id, actor_type, actor_id, via, changes, "
    "metadata, client_address, user_agent, created_at, updated_at) VALUES ('created', 'products', 1, NULL, 'system', "
    "'test', 'internal', '{}', '{}', NULL, NULL, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
)


def _url(tmp_path: Path) -> str:
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/change_log.db"


def _on_database[T](url: str, work: Callable[[Connection], T]) -> T:
    async def go() -> T:
        engine = create_async_engine(url, poolclass=pool.NullPool)
        try:
            async with engine.begin() as conn:
                return await conn.run_sync(work)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _drop_everything(conn: Connection) -> None:
    metadata = MetaData()
    metadata.reflect(conn)
    metadata.drop_all(conn)
    if conn.dialect.name == "postgresql":  # DROP TABLE leaves a trigger's function behind
        conn.execute(text("DROP FUNCTION IF EXISTS bast_changes_append_only()"))


def _purge() -> None:
    for name in PROJECT_MODULES:
        sys.modules.pop(name, None)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> Iterator[Path]:
    url = _url(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text("features = ['database', 'auth', 'organizations', 'audit']\n")
    (tmp_path / "clapp.py").write_text(APP)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", "change-log-migration-tests-secret-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "clapp:app")
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    _purge()
    _on_database(url, _drop_everything)
    try:
        yield tmp_path
    finally:
        _purge()
        bast_db.reset()
        _on_database(url, _drop_everything)


def ok(*args: str) -> Result:
    _purge()
    result = CliRunner().invoke(cli.main, list(args))
    assert result.exit_code == 0, (result.output, result.exception)
    return result


def _revisions(project: Path) -> list[Path]:
    return sorted((project / "migrations" / "versions").glob("*.py"))


def _refuses(url: str, statement: str) -> bool:
    try:
        _on_database(url, lambda conn: conn.execute(text(statement)))
    except DBAPIError:
        return True
    return False


def _count(url: str) -> int:
    return _on_database(url, lambda conn: conn.execute(text("SELECT COUNT(*) FROM bast_changes")).scalar_one())


def test_autogenerate_creates_the_table_and_both_triggers(project: Path) -> None:
    ok("migration:create", "-m", "initial")
    [revision] = _revisions(project)
    source = revision.read_text()
    assert "bast_changes" in source
    assert "bast_changes_no_update" in source
    assert "bast_changes_no_delete" in source


def test_migrated_table_refuses_update_and_delete_and_takes_inserts(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    _on_database(url, lambda conn: conn.execute(text(INSERT)))
    assert _count(url) == 1
    assert _refuses(url, "UPDATE bast_changes SET actor_id = NULL")
    assert _refuses(url, "DELETE FROM bast_changes")
    assert _count(url) == 1


def test_rollback_and_run_again(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    ok("migration:rollback")
    ok("migration:run")
    _on_database(url, lambda conn: conn.execute(text(INSERT)))
    assert _refuses(url, "DELETE FROM bast_changes")


def test_second_autogenerate_is_empty(project: Path) -> None:
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    again = ok("migration:create", "-m", "nothing changed")
    assert "No changes detected" in again.output, [path.read_text() for path in _revisions(project)[1:]]


COLUMN = "acting_organization_id"


def _without_the_column(project: Path) -> None:
    """The first migration as an app has it from before the column (17tnw2bwjaj)."""
    ok("migration:create", "-m", "initial")
    [revision] = _revisions(project)
    lines = revision.read_text().splitlines(keepends=True)
    kept = [line for line in lines if COLUMN not in line]
    assert len(lines) - len(kept) == 1
    revision.write_text("".join(kept))


def test_the_acting_organization_is_added_to_a_table_with_entries(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    _without_the_column(project)
    ok("migration:run")
    _on_database(url, lambda conn: conn.execute(text(INSERT)))
    ok("migration:create", "-m", "acting organization")
    [added] = [path.read_text() for path in _revisions(project) if "initial" not in path.name]
    assert COLUMN in added
    ok("migration:run")
    kept = _on_database(url, lambda conn: conn.execute(text(f"SELECT target_type, {COLUMN} FROM bast_changes")).all())
    assert [tuple(row) for row in kept] == [("products", None)]
    assert _refuses(url, f"UPDATE bast_changes SET {COLUMN} = 1")
    assert _refuses(url, "DELETE FROM bast_changes")
    _on_database(url, lambda conn: conn.execute(text(INSERT)))
    assert _count(url) == 2
    assert "No changes detected" in ok("migration:create", "-m", "nothing changed").output


def test_the_acting_organization_rolls_back(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    _without_the_column(project)
    ok("migration:run")
    ok("migration:create", "-m", "acting organization")
    ok("migration:run")
    _on_database(url, lambda conn: conn.execute(text(INSERT)))
    ok("migration:rollback")
    assert _count(url) == 1
    assert _refuses(url, "UPDATE bast_changes SET actor_id = NULL")
    assert _refuses(url, "DELETE FROM bast_changes")
    ok("migration:run")
    assert _refuses(url, "DELETE FROM bast_changes")
