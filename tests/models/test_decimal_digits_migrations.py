"""A `Decimal` field's digits and places in `panther migration:create` and `migrate` (17tnw2bu3a7).

A new table gets each field's declared NUMERIC(p, s); changing them writes an `alter_column` (a batch rebuild on
SQLite) that runs, keeps the rows, and rolls back; an undeclared field and an unchanged model write nothing. On the
test database (SQLite file, or `TEST_DATABASE_URL`).
"""

import asyncio
import os
import sys
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from sqlalchemy import Connection, MetaData, Numeric, make_url, pool, text
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import create_async_engine

from bast import cli
from bast.database import engine as bast_db

PROJECT_MODULES = ("dgapp", "dgmodels", "config", "config.app")

MODELS = """
from decimal import Decimal

from bast import Model, field


class DgStock(Model):
    qty: Decimal{qty}
    rate: Decimal{rate}
    plain: Decimal = Decimal("0")

    class Meta:
        global_model = True
"""

APP = """
from bast import Bast, Settings

app = Bast(modules=["dgmodels"], settings=Settings())
"""


def _url(tmp_path: Path) -> str:
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/decimal_digits.db"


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
    for name in PROJECT_MODULES:
        if name != "dgmodels":
            sys.modules.pop(name, None)


def _write_models(project: Path, qty: str, rate: str) -> None:
    (project / "dgmodels.py").write_text(MODELS.format(qty=qty, rate=rate))


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> Iterator[Path]:
    url = _url(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text("features = ['database']\n")
    (tmp_path / "dgapp.py").write_text(APP)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", "decimal-digits-migration-tests-secret-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "dgapp:app")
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
    _fresh_app_modules()
    return CliRunner().invoke(cli.main, list(args))


def ok(*args: str) -> Result:
    result = invoke(*args)
    assert result.exit_code == 0, (result.output, result.exception)
    return result


def _revisions(project: Path) -> list[Path]:
    return sorted((project / "migrations" / "versions").glob("*.py"))


def _nothing_changed(project: Path, count: int) -> None:
    again = ok("migration:create", "-m", "nothing changed")
    assert "No changes detected" in again.output, [path.read_text() for path in _revisions(project)[count:]]
    assert len(_revisions(project)) == count


def _reflected(url: str) -> dict[str, tuple[int | None, int | None]]:
    """Each NUMERIC column of the stock table, by name: the precision and scale the database reports."""

    def look(conn: Connection) -> dict[str, tuple[int | None, int | None]]:
        found: dict[str, tuple[int | None, int | None]] = {}
        for column in sa_inspect(conn).get_columns("dg_stocks"):
            sa_type = column["type"]
            if isinstance(sa_type, Numeric):
                found[column["name"]] = (sa_type.precision, sa_type.scale)
        return found

    return _on_database(url, look)


def _insert(url: str, qty: str, rate: str) -> None:
    _on_database(url, lambda conn: conn.execute(text(f"INSERT INTO dg_stocks (qty, rate, plain) VALUES ({qty}, {rate}, 0)")))


def _values(url: str) -> list[tuple[Decimal, Decimal]]:
    def look(conn: Connection) -> list[tuple[Decimal, Decimal]]:
        rows = conn.execute(text("SELECT qty, rate FROM dg_stocks ORDER BY id")).all()
        return [(Decimal(str(qty)), Decimal(str(rate))) for qty, rate in rows]

    return _on_database(url, look)


DECLARED = (' = field(max_digits=18, decimal_places=4)', ' = field(max_digits=6, decimal_places=3)')


def test_a_new_table_gets_its_declared_digits_and_a_second_create_is_empty(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    _write_models(project, *DECLARED)
    ok("migration:create", "-m", "initial")
    [first] = _revisions(project)
    source = first.read_text()
    assert "sa.Numeric(precision=18, scale=4)" in source and "sa.Numeric(precision=6, scale=3)" in source
    ok("migration:run")
    assert _reflected(url) == {"qty": (18, 4), "rate": (6, 3), "plain": (18, 2)}
    _insert(url, "1.2345", "7.125")
    assert _values(url) == [(Decimal("1.2345"), Decimal("7.125"))]
    _nothing_changed(project, 1)


def test_changing_digits_writes_alter_column_that_runs_and_rolls_back(project: Path) -> None:
    from bast.models import registry

    url = os.environ["DATABASE_URL"]
    database = _database(url)
    _write_models(project, "", ' = Decimal("0")')  # both undeclared: NUMERIC(18, 2)
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]  # the first models are forgotten after
        ok("migration:create", "-m", "initial")
        ok("migration:run")
    assert _reflected(url) == {"qty": (18, 2), "rate": (18, 2), "plain": (18, 2)}
    _insert(url, "1.25", "7.12")
    [first] = _revisions(project)

    sys.modules.pop("dgmodels", None)
    _write_models(project, *DECLARED)
    second = ok("migration:create", "-m", "digits")
    assert "No changes detected" not in second.output
    [revision] = [path for path in _revisions(project) if path != first]
    source = revision.read_text()
    assert source.count("alter_column(") == 4  # qty and rate, in the upgrade and the downgrade
    assert "type_=sa.Numeric(precision=18, scale=4)" in source and "type_=sa.Numeric(precision=6, scale=3)" in source
    assert "'plain'" not in source
    if database == "sqlite":
        assert "batch_alter_table('dg_stocks'" in source
    ok("migration:run")
    assert _reflected(url) == {"qty": (18, 4), "rate": (6, 3), "plain": (18, 2)}
    assert _values(url) == [(Decimal("1.25"), Decimal("7.12"))]
    _nothing_changed(project, 2)

    ok("migration:rollback")
    assert _reflected(url) == {"qty": (18, 2), "rate": (18, 2), "plain": (18, 2)}
    assert _values(url) == [(Decimal("1.25"), Decimal("7.12"))]
    ok("migration:run")
    assert _reflected(url) == {"qty": (18, 4), "rate": (6, 3), "plain": (18, 2)}
