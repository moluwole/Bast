"""`panther migration:create` adds `ck_users_email_lower` to a `users` table made by an earlier Bast (ticket
17tnw2bv189): the revision first counts the rows whose email is not lower-case and stops, before any change, if
there are any, naming the count, never an address. Otherwise it adds the check, rolls back, and a second
`migration:create` finds nothing. A new database gets the check with its table and no count. On the test database
(SQLite file, or `TEST_DATABASE_URL`).

The project harness is copied from `tests/public_ids/test_tablewide_migration.py` (a test module is not imported
from another)."""

import asyncio
import importlib
import os
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from sqlalchemy import Connection, MetaData, inspect, pool, text
from sqlalchemy.ext.asyncio import create_async_engine

from bast import cli
from bast.database import engine as bast_db

PROJECT_MODULES = ("elapp", "config", "config.app")

APP = """
from bast import Bast, Settings

app = Bast(modules=[], settings=Settings())
"""

CHECK = "ck_users_email_lower"
COUNT = "Bast: count the users rows whose email is not lower-case"


def _url(tmp_path: Path) -> str:
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/email_lower.db"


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
    url = _url(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text("features = ['database', 'auth']\n")
    (tmp_path / "elapp.py").write_text(APP)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", "email-lower-tests-secret-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "elapp:app")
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


def invoke(*args: str) -> Result:
    _purge()
    return CliRunner().invoke(cli.main, list(args))


def ok(*args: str) -> Result:
    result = invoke(*args)
    assert result.exit_code == 0, (result.output, result.exception)
    return result


def _revisions(project: Path) -> list[Path]:
    return sorted((project / "migrations" / "versions").glob("*.py"), key=lambda path: path.stat().st_mtime_ns)


def _add_users(*rows: tuple[str, bool]) -> None:
    """Save each `(email, is_deleted)` user as written: directly, past the doors that lower-case an address."""
    from bast._context import context, system
    from bast.auth import User

    async def go() -> None:
        app = importlib.import_module("elapp").app
        try:
            async with context(actor=system("test"), org=None) as ctx:
                ctx.session.add_all(
                    User(email=email, password_hash="x", name="A", is_deleted=deleted) for email, deleted in rows
                )
        finally:
            await app.database.engine.dispose()
            bast_db.reset()

    _purge()
    asyncio.run(go())


def _emails(url: str) -> list[str]:
    return _on_database(url, lambda conn: sorted(str(e) for e in conn.execute(text("SELECT email FROM users")).scalars()))


def _checks(url: str) -> set[str]:
    def look(conn: Connection) -> set[str]:
        if conn.dialect.name == "mssql":
            query = text("SELECT name FROM sys.check_constraints WHERE parent_object_id = OBJECT_ID('users')")
            return {str(name) for name in conn.execute(query).scalars()}
        return {str(c["name"]) for c in inspect(conn).get_check_constraints("users") if c.get("name")}

    return _on_database(url, look)


# The check's add (upgrade) and drop (downgrade) as this Bast writes them into the initial revision: each block ends
# with two blank lines (its parts are separated by one).
_CHECK_BLOCKS = re.compile(r"    # Bast: (?:add|drop) check ck_users_email_lower on users\n.*?\n\n\n", re.DOTALL)


def _database_made_by_an_earlier_bast(project: Path) -> None:
    """The initial revision, rewritten to make the `users` table an earlier Bast made (no check), run."""
    ok("migration:create", "-m", "initial")
    [first] = _revisions(project)
    source = first.read_text()
    assert len(_CHECK_BLOCKS.findall(source)) == 2, source
    first.write_text(_CHECK_BLOCKS.sub("", source))
    ok("migration:run")
    assert CHECK not in _checks(os.environ["DATABASE_URL"])


def test_a_new_database_gets_the_check_with_no_count(project: Path) -> None:
    ok("migration:create", "-m", "initial")
    [first] = _revisions(project)
    source = first.read_text()
    assert CHECK in source and COUNT not in source
    ok("migration:run")
    assert CHECK in _checks(os.environ["DATABASE_URL"])


def test_the_revision_counts_first_then_adds_the_check_and_round_trips(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    _database_made_by_an_earlier_bast(project)
    _add_users(("ada@example.test", False))

    ok("migration:create", "-m", "email lower")
    [_, second] = _revisions(project)
    source = second.read_text()
    upgrade, downgrade = source.split("def downgrade()")
    assert COUNT in upgrade and "UPGRADE.md" in upgrade
    assert upgrade.index(COUNT) < upgrade.index(CHECK)  # the count before any change
    assert "Bast: count" not in downgrade and CHECK in downgrade
    assert "from bast" not in source and "import bast" not in source

    ok("migration:run")
    assert CHECK in _checks(url)
    ok("migration:rollback")
    assert CHECK not in _checks(url)
    ok("migration:run")
    assert CHECK in _checks(url)
    again = ok("migration:create", "-m", "nothing changed")
    assert "No changes detected" in again.output, [path.read_text() for path in _revisions(project)[2:]]


def test_mixed_case_rows_stop_the_upgrade_naming_the_count_never_the_address(project: Path) -> None:
    """A soft-deleted row counts too: the check covers every row."""
    url = os.environ["DATABASE_URL"]
    _database_made_by_an_earlier_bast(project)
    _add_users(("Ada@Example.test", False), ("BOB@example.test", True), ("cy@example.test", False))
    before = _emails(url)

    ok("migration:create", "-m", "email lower")
    result = invoke("migration:run")
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception  # a clean CLI error, not a traceback
    said = result.output
    assert said.strip().splitlines()[-2:] == [
        "Error: users: 2 row(s) have an email that is not lower-case",
        "An account's email must be lower-case. See 'Lower-case emails in users' in UPGRADE.md.",
    ], said
    assert "Traceback" not in said
    for address in ("Ada@Example.test", "BOB@example.test", "ada@example.test", "bob@example.test"):
        assert address not in said
    assert CHECK not in _checks(url)
    assert _emails(url) == before  # nothing rewritten

    _on_database(url, lambda conn: conn.execute(text("UPDATE users SET email = lower(email)")))
    ok("migration:run")
    assert CHECK in _checks(url)

