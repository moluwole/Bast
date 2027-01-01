"""The refresh token's sign-in columns (`session_expires_at`, `credential`; 17tnw2bux88) on a database from before
them, in `migration:create` and `migration:run`: the first revision is edited into the old `refresh_tokens` table and
migrated; the next `migration:create` adds both columns, nullable; a third finds nothing. On the test database
(SQLite file, or `TEST_DATABASE_URL`)."""

import asyncio
import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from sqlalchemy import Connection, MetaData, pool
from sqlalchemy.ext.asyncio import create_async_engine

from bast import cli
from bast.database import engine as bast_db

PROJECT_MODULES = ("tokapp", "config", "config.app")
NEW_COLUMNS = ("session_expires_at", "credential")
APP = """
from bast import Bast, Settings

app = Bast(settings=Settings())
"""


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


def _purge() -> None:
    for name in PROJECT_MODULES:
        sys.modules.pop(name, None)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> Iterator[Path]:
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/refresh_tokens.db"
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text("features = ['database', 'auth']\n")
    (tmp_path / "tokapp.py").write_text(APP)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", "refresh-token-migration-tests-secret-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "tokapp:app")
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
    return sorted((project / "migrations" / "versions").glob("*.py"), key=lambda path: path.stat().st_mtime_ns)


def _as_before(revision: Path) -> None:
    """Edit the first revision's `refresh_tokens` table into the one from before the two columns."""
    source = revision.read_text()
    start = source.index("'refresh_tokens'")
    end = source.index("\n    )", start)
    lines = source[start:end].split("\n")
    kept = [line for line in lines if not any(f"'{name}'" in line for name in NEW_COLUMNS)]
    assert len(lines) - len(kept) == len(NEW_COLUMNS), lines
    revision.write_text(source[:start] + "\n".join(kept) + source[end:])


def _columns(conn: Connection) -> dict[str, bool]:
    from sqlalchemy import inspect

    return {column["name"]: column["nullable"] for column in inspect(conn).get_columns("refresh_tokens")}


def test_the_sign_in_columns_migrate_and_a_second_autogenerate_is_empty(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    ok("migration:create", "-m", "initial")
    [first] = _revisions(project)
    _as_before(first)
    ok("migration:run")
    assert not set(NEW_COLUMNS) & set(_on_database(url, _columns))

    ok("migration:create", "-m", "sign-in caps")
    second = _revisions(project)[-1].read_text()
    for name in NEW_COLUMNS:
        assert f"'{name}'" in second, second
    ok("migration:run")
    columns = _on_database(url, _columns)
    assert all(columns[name] for name in NEW_COLUMNS)  # both nullable

    again = ok("migration:create", "-m", "nothing changed")
    assert "No changes detected" in again.output, _revisions(project)[-1].read_text()
