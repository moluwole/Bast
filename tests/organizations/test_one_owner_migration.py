"""`ORGANIZATION_OWNERS=one` in `migration:create` and `migration:run` (17tnw2bv7we): an app made with "many" that
turns "one" on gets a revision that creates `uq_memberships_one_owner` (on MariaDB with its invisible column), a
second `migration:create` finds nothing, the database then refuses a second owner, and the rollback takes the index
away. Turning "many" back on writes the drop. An organization that already has two owners fails the upgrade. On the
test database (SQLite file, or `TEST_DATABASE_URL`)."""

import asyncio
import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from sqlalchemy import Connection, MetaData, pool, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from bast import cli
from bast.database import engine as bast_db

PROJECT_MODULES = ("ownapp", "config", "config.app")
APP = """
from bast import Bast, Settings

app = Bast(settings=Settings())
"""
INDEX = "uq_memberships_one_owner"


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
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/owners.db"
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text("features = ['database', 'auth', 'organizations']\n")
    (tmp_path / "ownapp.py").write_text(APP)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", "one-owner-migration-tests-secret-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "ownapp:app")
    monkeypatch.delenv("ORGANIZATION_OWNERS", raising=False)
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


def _organization_with_owner(conn: Connection) -> int:
    now = "CURRENT_TIMESTAMP"
    conn.execute(text(f"INSERT INTO organizations (name, slug, created_at, updated_at) VALUES ('A', 'a', {now}, {now})"))
    org = conn.execute(text("SELECT id FROM organizations")).scalar_one()
    for n in (1, 2):
        conn.execute(
            text(
                "INSERT INTO users (email, password_hash, name, is_active, created_at, updated_at) "
                f"VALUES (:email, 'x', 'U', :active, {now}, {now})"
            ),
            {"email": f"u{n}@example.com", "active": True},
        )
    _membership(conn, 1, org, "owner")
    return int(org)


def _membership(conn: Connection, n: int, org: int, role: str) -> None:
    now = "CURRENT_TIMESTAMP"
    user = conn.execute(text("SELECT id FROM users WHERE email = :e"), {"e": f"u{n}@example.com"}).scalar_one()
    conn.execute(
        text(
            "INSERT INTO memberships (user_id, organization_id, role, created_at, updated_at) "
            f"VALUES (:user, :org, :role, {now}, {now})"
        ),
        {"user": user, "org": org, "role": role},
    )


def _second_owner(org: int) -> Callable[[Connection], None]:
    return lambda conn: _membership(conn, 2, org, "owner")


def _index_present(conn: Connection) -> bool:
    from sqlalchemy import inspect

    inspector = inspect(conn)
    names = {index["name"] for index in inspector.get_indexes("memberships")}
    try:
        names |= {constraint["name"] for constraint in inspector.get_unique_constraints("memberships")}
    except NotImplementedError:  # SQL Server reflects unique indexes only (above)
        pass
    return INDEX in names


def test_turning_one_owner_on_and_off_migrates_and_rolls_back(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = os.environ["DATABASE_URL"]
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    org = _on_database(url, _organization_with_owner)

    monkeypatch.setenv("ORGANIZATION_OWNERS", "one")
    ok("migration:create", "-m", "one owner")
    revision = _revisions(project)[-1].read_text()
    assert INDEX in revision, revision
    ok("migration:run")
    assert _on_database(url, _index_present)
    with pytest.raises(IntegrityError):
        _on_database(url, _second_owner(org))
    again = ok("migration:create", "-m", "nothing changed")
    assert "No changes detected" in again.output, _revisions(project)[-1].read_text()

    ok("migration:rollback")
    assert not _on_database(url, _index_present)
    _on_database(url, _second_owner(org))  # no index: a second owner goes in

    _on_database(url, lambda conn: conn.execute(text("DELETE FROM memberships WHERE role = 'owner' AND user_id <> 1")))
    ok("migration:run")
    monkeypatch.setenv("ORGANIZATION_OWNERS", "many")
    ok("migration:create", "-m", "many owners again")
    assert INDEX in _revisions(project)[-1].read_text()
    ok("migration:run")
    assert not _on_database(url, _index_present)


def test_an_organization_with_two_owners_fails_the_upgrade(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = os.environ["DATABASE_URL"]
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    org = _on_database(url, _organization_with_owner)
    _on_database(url, _second_owner(org))

    monkeypatch.setenv("ORGANIZATION_OWNERS", "one")
    ok("migration:create", "-m", "one owner")
    _purge()
    result = CliRunner().invoke(cli.main, ["migration:run"])
    assert result.exit_code != 0
    assert not _on_database(url, _index_present)
