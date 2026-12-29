"""A `float` field's column in `panther migration:create` and `migration:run` (17tnw2bwwgh).

A new table gets a 64-bit column. A 32-bit one, as Bast wrote it on MySQL and MariaDB before, gets one `alter_column`
that keeps its rows and rolls back. Each test runs the revision files `migration:create` wrote, on the test database
(SQLite file, or `TEST_DATABASE_URL`).
"""

import asyncio
import os
import re
import struct
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result
from sqlalchemy import Connection, MetaData, make_url, pool, text
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import create_async_engine

from bast import cli
from bast.database import engine as bast_db
from bast.models import registry

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

PROJECT_MODULES = ("fpapp", "fpmodels", "config", "config.app")

MODELS = """
from bast import Model


class FpItem(Model):
    name: str = ""
{fields}
    class Meta:
        global_model = True
"""
FLOATS = "    score: float\n    ratio: float | None = None\n"

APP = """
from bast import Bast, Settings

app = Bast(modules=["fpmodels"], settings=Settings())
"""

NARROW = {"mysql": "sa.Float()", "mariadb": "sa.Float()"}
"""The 32-bit column of each database, as a revision writes it: what Bast wrote on MySQL and MariaDB; `REAL` elsewhere."""


def _sqlite_url(tmp_path: Path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path}/floats.db"


def _url(tmp_path: Path) -> str:
    return os.environ.get("TEST_DATABASE_URL") or _sqlite_url(tmp_path)


def _database(url: str) -> str:
    backend = make_url(url).get_backend_name()
    return {"postgres": "postgresql"}.get(backend, backend)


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


def _fresh_app_modules() -> None:
    """Forget the app and its models, so the next command builds them from the files (a model is declared once)."""
    for name, model in list(registry.models.items()):
        if model.__module__ == "fpmodels":
            registry.unregister(name)
    _purge()


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> Iterator[Path]:
    url = _url(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text("features = ['database']\n")
    (tmp_path / "fpapp.py").write_text(APP)
    _write_models(tmp_path, FLOATS)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", "float-precision-migration-tests-secret-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "fpapp:app")
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    _purge()
    _on_database(url, _drop_everything)
    try:
        yield tmp_path
    finally:
        _fresh_app_modules()
        bast_db.reset()
        _on_database(url, _drop_everything)


def _write_models(project: Path, fields: str) -> None:
    (project / "fpmodels.py").write_text(MODELS.format(fields=fields))


def ok(*args: str) -> Result:
    _fresh_app_modules()
    result = CliRunner().invoke(cli.main, list(args))
    assert result.exit_code == 0, (result.output, result.exception)
    return result


def _revisions(project: Path) -> list[Path]:
    return sorted((project / "migrations" / "versions").glob("*.py"), key=lambda path: path.stat().st_mtime_ns)


def _nothing_changed(project: Path) -> None:
    count = len(_revisions(project))
    again = ok("migration:create", "-m", "nothing changed")
    assert "No changes detected" in again.output, _revisions(project)[-1].read_text()
    assert len(_revisions(project)) == count


def _start_with_32_bits(project: Path, url: str, *, default: str = "") -> None:
    """The first revision, written as an app of before has it: `score` and `ratio` in 32-bit columns; then migrated."""
    ok("migration:create", "-m", "initial")
    [first] = _revisions(project)
    narrow = NARROW.get(_database(url), "sa.REAL()")
    source, changed = re.subn(
        r"sa\.Column\('(score|ratio)', .*, nullable=(True|False)\)",
        lambda found: f"sa.Column('{found[1]}', {narrow}, nullable={found[2]}{default})",
        first.read_text(),
    )
    assert changed == 2, source
    first.write_text(source)
    ok("migration:run")


def _columns(url: str) -> dict[str, dict[str, Any]]:
    def look(conn: Connection) -> dict[str, dict[str, Any]]:
        return {str(column["name"]): dict(column) for column in sa_inspect(conn).get_columns("fp_items")}

    return _on_database(url, look)


def _insert(url: str, *scores: float) -> None:
    def add(conn: Connection) -> None:
        for score in scores:
            conn.execute(text("INSERT INTO fp_items (name, score) VALUES ('a', :score)"), {"score": score})

    _on_database(url, add)


def _scores(url: str) -> list[float]:
    return _on_database(url, lambda conn: list(conn.execute(text("SELECT score FROM fp_items ORDER BY id")).scalars()))


def _32_bits(value: float) -> float:
    return struct.unpack("f", struct.pack("f", value))[0]


def test_a_new_table_holds_floats_exactly_and_a_second_create_is_empty(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    _insert(url, 0.1, 1 / 3, 16777217.0)
    assert _scores(url) == [0.1, 1 / 3, 16777217.0]
    _nothing_changed(project)


def test_a_32_bit_column_is_widened_by_a_revision_that_runs_and_rolls_back(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    if _database(url) == "sqlite":
        pytest.skip("SQLite has no 32-bit column")
    _start_with_32_bits(project, url)
    _insert(url, 0.1, 2.5)

    created = ok("migration:create", "-m", "floats")
    assert "No changes detected" not in created.output
    source = _revisions(project)[-1].read_text()
    assert source.count("alter_column(") == 4, source  # score and ratio, in the upgrade and the downgrade
    ok("migration:run")
    assert _scores(url) == [_32_bits(0.1), 2.5]  # what the column held: the digits it lost do not come back
    columns = _columns(url)
    assert (columns["score"]["nullable"], columns["ratio"]["nullable"]) == (False, True)
    _insert(url, 0.1)
    assert _scores(url)[-1] == 0.1
    _nothing_changed(project)

    ok("migration:rollback")
    assert len(_scores(url)) == 3
    ok("migration:run")
    assert _scores(url)[0] == _32_bits(0.1)
    _nothing_changed(project)


def test_widening_keeps_a_default_the_column_was_given_by_hand(project: Path) -> None:
    """MySQL and MariaDB's `MODIFY` drops whatever part of the column it does not repeat."""
    url = os.environ["DATABASE_URL"]
    if _database(url) not in ("mysql", "mariadb"):
        pytest.skip("only MySQL and MariaDB restate the whole column")
    _start_with_32_bits(project, url, default=", server_default='1.5'")
    ok("migration:create", "-m", "floats")
    ok("migration:run")
    _on_database(url, lambda conn: conn.execute(text("INSERT INTO fp_items (name) VALUES ('a')")))
    assert _scores(url) == [1.5]


def test_a_table_s_revision_written_on_sqlite_holds_floats_exactly_on_the_test_database(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An app that develops on SQLite and deploys to MySQL runs the one file on both."""
    url = os.environ["DATABASE_URL"]
    if _database(url) == "sqlite":
        pytest.skip("needs a TEST_DATABASE_URL that is not SQLite")
    monkeypatch.setenv("DATABASE_URL", _sqlite_url(tmp_path))
    ok("migration:create", "-m", "initial")
    bast_db.reset()
    monkeypatch.setenv("DATABASE_URL", url)
    ok("migration:run")
    _insert(url, 0.1)
    assert _scores(url) == [0.1]
    _nothing_changed(project)


def test_the_widening_revision_does_nothing_on_sqlite_with_the_upgrade_guide_s_two_lines(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revision generated off SQLite changes a column in a way SQLite refuses, and there is nothing to change there."""
    url = os.environ["DATABASE_URL"]
    if _database(url) == "sqlite":
        pytest.skip("needs a TEST_DATABASE_URL that is not SQLite")
    _start_with_32_bits(project, url)
    ok("migration:create", "-m", "floats")
    revision = _revisions(project)[-1]
    skip = '    if op.get_context().dialect.name == "sqlite":\n        return  # already 64 bits\n'
    source, added = re.subn(r"(def (?:up|down)grade\(\) -> None:\n(?:    \"\"\".*\"\"\"\n)?)", lambda found: found[1] + skip, revision.read_text())
    assert added == 2, source
    revision.write_text(source)
    for database in (_sqlite_url(tmp_path), url):
        bast_db.reset()
        monkeypatch.setenv("DATABASE_URL", database)
        ok("migration:run")
        _insert(database, 0.1)
        assert _scores(database) == [0.1]
        _nothing_changed(project)
        ok("migration:rollback")
        ok("migration:run")


def test_a_sqlite_real_column_is_already_right(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    if _database(url) != "sqlite":
        pytest.skip("only SQLite stores REAL in 64 bits")
    _start_with_32_bits(project, url)
    _insert(url, 0.1)
    assert _scores(url) == [0.1]
    _nothing_changed(project)


def test_a_dropped_32_bit_column_comes_back_holding_floats_exactly(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    _start_with_32_bits(project, url)
    _write_models(project, "    score: float\n")
    created = ok("migration:create", "-m", "drop ratio")
    assert "WARNING: the rollback" not in created.output, created.output  # it runs on every database
    ok("migration:run")
    assert "ratio" not in _columns(url)
    ok("migration:rollback")
    _on_database(url, lambda conn: conn.execute(text("INSERT INTO fp_items (name, score, ratio) VALUES ('a', 1, :r)"), {"r": 0.1}))
    [ratio] = _on_database(url, lambda conn: list(conn.execute(text("SELECT ratio FROM fp_items")).scalars()))
    found = _on_database(url, lambda conn: conn.execute(text("SELECT COUNT(*) FROM fp_items WHERE ratio = :r"), {"r": 0.1}).scalar_one())
    assert (ratio, found) == (0.1, 1)
