"""Adding `SoftDelete` to a model that already has rows, in `migration:create` and `migration:run` (17tnw2bu95x).

The revision adds `is_deleted` NOT NULL with a false default, so rows that were there read as live and still
round-trip, and a second `migration:create` with no model change finds nothing. On the test database (SQLite file,
or `TEST_DATABASE_URL`).
"""

import asyncio
import importlib
import os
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

PROJECT_MODULES = ("sdapp", "sdmodels", "config", "config.app")
MODELS = """
from bast import Model, SoftDelete, field


class SdThing({base}):
    name: str = field(max_length=100)

    class Meta:
        global_model = True
"""


def _write_models(project: Path, soft: bool) -> None:
    (project / "sdmodels.py").write_text(MODELS.format(base="SoftDelete" if soft else "Model"))


APP = """
from bast import Bast, Settings

app = Bast(modules=["sdmodels"], settings=Settings())
"""


def _url(tmp_path: Path) -> str:
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/soft_delete.db"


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
    """Forget the app and its config, so the next command builds the app afresh (the models stay imported: a model
    is declared once)."""
    for name in PROJECT_MODULES:
        if name != "sdmodels":
            sys.modules.pop(name, None)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> Iterator[Path]:
    url = _url(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text("features = ['database', 'auth', 'organizations']\n")
    (tmp_path / "sdapp.py").write_text(APP)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", "soft-delete-migration-tests-secret-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "sdapp:app")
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




def _insert_rows(url: str) -> None:
    def insert(conn: Connection) -> None:
        for name in ("one", "two"):
            conn.execute(
                text("INSERT INTO sd_things (name, created_at, updated_at) VALUES (:name, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"),
                {"name": name},
            )

    _on_database(url, insert)


def _flags(url: str) -> list[Any]:
    return _on_database(url, lambda conn: [tuple(row) for row in conn.execute(text("SELECT name, is_deleted FROM sd_things ORDER BY name"))])


def _add_soft_delete(project: Path, url: str) -> None:
    """Models without SoftDelete, migrated, with two rows; then the same model with SoftDelete, migrated."""
    from bast.models import registry

    _write_models(project, soft=False)
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]  # the first models are forgotten after
        ok("migration:create", "-m", "initial")
        ok("migration:run")
    _insert_rows(url)
    sys.modules.pop("sdmodels", None)
    _write_models(project, soft=True)
    second = ok("migration:create", "-m", "add soft delete")
    assert "No changes detected" not in second.output
    assert "is_deleted" in _revisions(project)[-1].read_text()
    ok("migration:run")


def test_adding_soft_delete_to_a_table_with_rows_migrates_and_round_trips(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    _add_soft_delete(project, url)
    assert [(name, bool(flag)) for name, flag in _flags(url)] == [("one", False), ("two", False)]

    async def go() -> tuple[list[str], list[str], list[str]]:
        app = importlib.import_module("sdapp").app
        models = importlib.import_module("sdmodels")
        try:
            from bast._context import context, system

            async with context(actor=system("test"), org=None):
                [first] = await models.SdThing.query().where(name="one").get()
                await first.soft_delete()
            async with context(actor=system("test"), org=None):
                live = [row.name for row in await models.SdThing.query().get()]
                deleted = [row.name for row in await models.SdThing.query().only_deleted().get()]
                [deleted_one] = await models.SdThing.query().only_deleted().get()
                await deleted_one.restore()
            async with context(actor=system("test"), org=None):
                restored = [row.name for row in await models.SdThing.query().get()]
            return live, deleted, restored
        finally:
            await app.database.engine.dispose()
            bast_db.reset()

    _fresh_app_modules()
    live, deleted, restored = asyncio.run(go())
    assert (live, deleted, sorted(restored)) == (["two"], ["one"], ["one", "two"])


def test_second_autogenerate_is_empty(project: Path) -> None:
    _add_soft_delete(project, os.environ["DATABASE_URL"])
    _nothing_changed(project, 2)
