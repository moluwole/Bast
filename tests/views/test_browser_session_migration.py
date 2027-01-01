"""The browser session's `remembered` column (17tnw2bux88) on a database from before it, in `migration:create` and
`migration:run`: the first revision is edited into the old `browser_sessions` table, migrated and given a session;
the next `migration:create` adds the column, NOT NULL with a server default, so the session reads as not remembered;
a third finds nothing. On the test database (SQLite file, or `TEST_DATABASE_URL`)."""

import asyncio
import os
import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from sqlalchemy import Connection, MetaData, pool, text
from sqlalchemy.ext.asyncio import create_async_engine

from bast import cli
from bast.database import engine as bast_db

PROJECT_MODULES = ("sessapp", "config", "config.app")
NEW_COLUMNS = ("remembered",)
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
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/browser_sessions.db"
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text("features = ['database', 'auth', 'views']\n")
    (tmp_path / "sessapp.py").write_text(APP)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", "browser-session-migration-tests-secret-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "sessapp:app")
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
    """Edit the first revision's `browser_sessions` table into the one from before the column."""
    source = revision.read_text()
    start = source.index("'browser_sessions'")
    end = source.index("\n    )", start)
    lines = source[start:end].split("\n")
    kept = [line for line in lines if not any(f"'{name}'" in line for name in NEW_COLUMNS)]
    assert len(lines) - len(kept) == len(NEW_COLUMNS), lines
    revision.write_text(source[:start] + "\n".join(kept) + source[end:])


def _session(conn: Connection) -> None:
    now = "CURRENT_TIMESTAMP"
    conn.execute(
        text(
            "INSERT INTO users (email, name, password_hash, is_active, created_at, updated_at)"
            f" VALUES ('ada@example.com', 'Ada', 'x', :yes, {now}, {now})"
        ),
        {"yes": True},
    )
    user_id = conn.execute(text("SELECT id FROM users")).scalar_one()
    later = datetime(2999, 1, 1, tzinfo=UTC)  # text on SQLite, whose default datetime adapter is deprecated
    at: Any = later.strftime("%Y-%m-%d %H:%M:%S") if conn.dialect.name == "sqlite" else later
    conn.execute(
        text(
            "INSERT INTO browser_sessions (user_id, token_hash, generation, csrf_secret, last_seen_at, expires_at,"
            f" created_at, updated_at) VALUES (:user, :hash, 0, 'c', :at, :at, {now}, {now})"
        ),
        {"user": user_id, "hash": "h" * 64, "at": at},
    )


def _remembered(conn: Connection) -> Any:
    return conn.execute(text("SELECT remembered FROM browser_sessions")).scalar_one()


def _columns(conn: Connection) -> dict[str, bool]:
    from sqlalchemy import inspect

    return {column["name"]: column["nullable"] for column in inspect(conn).get_columns("browser_sessions")}


def test_the_remembered_column_migrates_a_table_with_rows_and_a_second_autogenerate_is_empty(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    ok("migration:create", "-m", "initial")
    [first] = _revisions(project)
    _as_before(first)
    ok("migration:run")
    assert "remembered" not in _on_database(url, _columns)
    _on_database(url, _session)

    ok("migration:create", "-m", "remembered sessions")
    second = _revisions(project)[-1].read_text()
    assert "'remembered'" in second and "server_default" in second, second
    ok("migration:run")
    assert _on_database(url, _columns)["remembered"] is False  # NOT NULL
    assert not _on_database(url, _remembered)  # the session from before reads as not remembered

    again = ok("migration:create", "-m", "nothing changed")
    assert "No changes detected" in again.output, _revisions(project)[-1].read_text()
