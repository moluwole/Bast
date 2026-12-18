"""The invitation delivery columns on a database from before them, in `migration:create` and `migration:run`
(17tnw2bux87).

The first revision is edited into the old `invitations` table (none of the six delivery columns, and `expires_at`
NOT NULL), migrated, and given an open invitation. The next `migration:create` adds the six columns and makes
`expires_at` nullable; the row comes out `sent`, with no deliveries, and still usable; a third finds nothing. On the
test database (SQLite file, or `TEST_DATABASE_URL`).
"""

import asyncio
from datetime import UTC, datetime
import os
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result
from sqlalchemy import Connection, MetaData, pool, text
from sqlalchemy.ext.asyncio import create_async_engine

from bast import cli
from bast.database import engine as bast_db

PROJECT_MODULES = ("invapp", "config", "config.app")
NEW_COLUMNS = ("delivery_status", "delivery_failure", "deliveries", "last_delivered_at", "sent_at", "cancelled_at")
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
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/invitations.db"
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text("features = ['database', 'auth', 'organizations', 'mail']\n")
    (tmp_path / "invapp.py").write_text(APP)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", "invitation-migration-tests-secret-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "invapp:app")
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
    """Edit the first revision's `invitations` table into the one from before the delivery columns."""
    source = revision.read_text()
    start = source.index("'invitations'")
    end = source.index("\n    )", start)
    table = source[start:end]
    lines = table.split("\n")
    kept = [line for line in lines if not any(f"'{name}'" in line for name in NEW_COLUMNS)]
    assert len(lines) - len(kept) == len(NEW_COLUMNS), table
    old = "\n".join(kept)
    old, count = re.subn(r"(sa\.Column\('expires_at', .*?)nullable=True", r"\1nullable=False", old)
    assert count == 1, table
    revision.write_text(source[:start] + old + source[end:])


def _invite(conn: Connection) -> None:
    now = "CURRENT_TIMESTAMP"
    conn.execute(text(f"INSERT INTO organizations (name, slug, created_at, updated_at) VALUES ('A', 'a', {now}, {now})"))
    org_id = conn.execute(text("SELECT id FROM organizations")).scalar_one()
    later = datetime(2999, 1, 1, tzinfo=UTC)  # text on SQLite, whose default datetime adapter is deprecated
    expires: Any = later.strftime("%Y-%m-%d %H:%M:%S") if conn.dialect.name == "sqlite" else later
    conn.execute(
        text(
            "INSERT INTO invitations (organization_id, email, role, token_hash, expires_at, created_at, updated_at)"
            f" VALUES (:org, 'clara@example.com', 'member', :hash, :expires, {now}, {now})"
        ),
        {"org": org_id, "hash": "h" * 64, "expires": expires},
    )


def _row(conn: Connection) -> dict[str, Any]:
    columns = ", ".join(NEW_COLUMNS)
    return dict(conn.execute(text(f"SELECT {columns}, expires_at FROM invitations")).mappings().one())


def test_the_delivery_columns_migrate_a_table_with_rows_and_a_second_autogenerate_is_empty(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    ok("migration:create", "-m", "initial")
    [first] = _revisions(project)
    _as_before(first)
    ok("migration:run")
    _on_database(url, _invite)

    ok("migration:create", "-m", "invitation delivery")
    second = _revisions(project)[-1].read_text()
    for name in NEW_COLUMNS:
        assert f"'{name}'" in second, second
    assert "expires_at" in second and "nullable=True" in second, second
    ok("migration:run")

    row = _on_database(url, _row)
    assert row["delivery_status"] == "sent"
    assert row["deliveries"] == 0
    assert [row[name] for name in ("delivery_failure", "last_delivered_at", "sent_at", "cancelled_at")] == [None] * 4
    assert row["expires_at"] is not None

    again = ok("migration:create", "-m", "nothing changed")
    assert "No changes detected" in again.output, _revisions(project)[-1].read_text()
