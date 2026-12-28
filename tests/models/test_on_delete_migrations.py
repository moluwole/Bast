"""ON DELETE on a belongs-to in `panther migration:create` and `migrate` (17tnw2bu798, gap G33).

A new table's revision carries the foreign key's `ondelete`, a change of `on_delete` rewrites the key (on SQLite a
batch rebuild that keeps the table's indexes and triggers), and a second `migration:create` with no model change
finds nothing, on every database. SQL Server's DDL leaves the clause out (NO ACTION), so there the database has
NO ACTION and autogenerate reads it as the model's value. On the test database (SQLite file, or
`TEST_DATABASE_URL`).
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

PROJECT_MODULES = ("odapp", "odmodels", "config", "config.app")
FOREIGN_KEY = "fk_od_items_owner_id_od_owners"
SQL = {"set_null": "SET NULL", "cascade": "CASCADE", "restrict": "RESTRICT"}

MODELS = """
from bast import Index, Lower, Model, Trigger, field


class OdOwner(Model):
    name: str = field(max_length=100)


class OdItem(Model):
    name: str = field(max_length=100, index=True)
    owner: OdOwner | None{on_delete}
{meta}
"""

# On SQLite, an expression index and a trigger: an Alembic batch rebuild loses both, and Bast keeps them.
SQLITE_META = """
    class Meta:
        indexes = [Index(Lower("name"))]
        triggers = [
            Trigger(
                "od_items_no_forbidden",
                create={"sqlite": "CREATE TRIGGER od_items_no_forbidden BEFORE INSERT ON od_items "
                "WHEN NEW.name = 'forbidden' BEGIN SELECT RAISE(ABORT, 'forbidden name'); END"},
                drop={"sqlite": "DROP TRIGGER od_items_no_forbidden"},
            )
        ]
"""

APP = """
from bast import Bast, Settings

app = Bast(modules=["odmodels"], settings=Settings())
"""


def _url(tmp_path: Path) -> str:
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/on_delete.db"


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
        if name != "odmodels":
            sys.modules.pop(name, None)


def _write_models(project: Path, action: str | None) -> None:
    on_delete = "" if action is None else f' = field(on_delete="{action}")'
    meta = SQLITE_META if _database(os.environ["DATABASE_URL"]) == "sqlite" else ""
    (project / "odmodels.py").write_text(MODELS.format(on_delete=on_delete, meta=meta))


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> Iterator[Path]:
    url = _url(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text("features = ['database', 'auth', 'organizations']\n")
    (tmp_path / "odapp.py").write_text(APP)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", "on-delete-migration-tests-secret-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "odapp:app")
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


def _reflected_on_delete(url: str) -> str | None:
    """The `ondelete` the database reports for the item's key to its owner (None for NO ACTION)."""

    def look(conn: Connection) -> str | None:
        [key] = [fk for fk in sa_inspect(conn).get_foreign_keys("od_items") if fk["referred_table"] == "od_owners"]
        found = key.get("options", {}).get("ondelete")
        return None if found is None or str(found).upper() == "NO ACTION" else str(found).upper()

    return _on_database(url, look)


def _expected_on_delete(database: str, action: str) -> set[str | None]:
    """What the database reports for `action`'s key: SQL Server holds none (NO ACTION); MySQL and MariaDB take
    RESTRICT as their default and may report it as none."""
    if database == "mssql":
        return {None}
    if action == "restrict" and database in ("mysql", "mariadb"):
        return {None, "RESTRICT"}
    return {SQL[action]}


def _schema_objects(url: str) -> set[str]:
    """The names of the item table's indexes and triggers the database has (Bast's own catalog queries)."""
    from bast.models.ddl import trigger_names
    from bast.models.migrate import _INDEX_NAMES, _names  # pyright: ignore[reportPrivateUsage]

    return _on_database(url, lambda conn: _names(conn, _INDEX_NAMES, "od_items") | trigger_names(conn, "od_items"))


def test_a_new_table_gets_the_clause_and_a_second_create_is_empty(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    database = _database(url)
    _write_models(project, "set_null")
    ok("migration:create", "-m", "initial")
    [first] = _revisions(project)
    assert "ondelete='SET NULL'" in first.read_text()
    ok("migration:run")
    assert _reflected_on_delete(url) in _expected_on_delete(database, "set_null")
    _nothing_changed(project, 1)


@pytest.mark.parametrize("action", ["set_null", "cascade", "restrict"])
def test_changing_on_delete_rewrites_the_key_and_round_trips(project: Path, action: str) -> None:
    """From the default (no ON DELETE) to `action`. On SQL Server the DDL holds no ON DELETE either way, so the
    key is NO ACTION before and after: the change writes no revision at all (autogenerate reads the reflected
    NO ACTION as the model's value), and Bast runs the action in the flush. On MySQL and MariaDB, RESTRICT is the
    default and is what the key already does: the database reports it as none and Alembic reads that as RESTRICT,
    so the change to `restrict` writes no revision there either."""
    from bast.models import registry

    url = os.environ["DATABASE_URL"]
    database = _database(url)
    _write_models(project, None)
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]  # the first models are forgotten after
        ok("migration:create", "-m", "initial")
        ok("migration:run")
    assert _reflected_on_delete(url) is None
    [first] = _revisions(project)
    kept = _schema_objects(url)
    if database == "sqlite":
        assert "od_items_no_forbidden" in kept

    sys.modules.pop("odmodels", None)
    _write_models(project, action)
    if database == "mssql" or (action == "restrict" and database in ("mysql", "mariadb")):
        _nothing_changed(project, 1)
        return
    second = ok("migration:create", "-m", f"on delete {action}")
    assert "No changes detected" not in second.output
    [revision] = [path for path in _revisions(project) if path != first]
    source = revision.read_text()
    prefix = "batch_op" if database == "sqlite" else "op"  # on SQLite, a batch rebuild
    assert f".drop_constraint({prefix}.f('{FOREIGN_KEY}')" in source
    assert f".create_foreign_key({prefix}.f('{FOREIGN_KEY}')" in source and f"ondelete='{SQL[action]}'" in source
    if database == "sqlite":
        assert "batch_alter_table('od_items'" in source
    ok("migration:run")
    assert _reflected_on_delete(url) in _expected_on_delete(database, action)
    assert kept <= _schema_objects(url)  # the rebuild lost no index or trigger
    _nothing_changed(project, 2)

    ok("migration:rollback")
    assert _reflected_on_delete(url) is None
    assert kept <= _schema_objects(url)
    ok("migration:run")
    assert _reflected_on_delete(url) in _expected_on_delete(database, action)
    assert kept <= _schema_objects(url)
    _nothing_changed(project, 2)


def test_behaviour_after_migrating(project: Path) -> None:
    from bast._context import context, system
    from bast.organizations import Organization

    _write_models(project, "set_null")
    ok("migration:create", "-m", "initial")
    ok("migration:run")

    async def go() -> list[Any]:
        app = importlib.import_module("odapp").app
        models = importlib.import_module("odmodels")
        try:
            async with context(actor=system("test"), org=None) as ctx:
                organization = Organization(name="a", slug=f"a-{os.urandom(4).hex()}")
                ctx.session.add(organization)
            async with context(actor=system("test"), org=organization.id):
                owner = models.OdOwner(name="Ada")
                await owner.save()
                await models.OdItem(name="Lamp", owner=owner).save()
            async with context(actor=system("test"), org=organization.id):
                [owner] = await models.OdOwner.query().get()
                await owner.delete()
            async with context(actor=system("test"), org=organization.id):
                return [(item.name, item.owner_id) for item in await models.OdItem.query().get()]
        finally:
            await app.database.engine.dispose()
            bast_db.reset()

    _fresh_app_modules()
    assert asyncio.run(go()) == [("Lamp", None)]
    count = _on_database(os.environ["DATABASE_URL"], lambda conn: conn.execute(text("SELECT COUNT(*) FROM od_owners")).scalar())
    assert count == 0


STAMPS = """
from bast import Model, field
from bast.auth import User


class OdDoc(Model):
    title: str = field(max_length=100)
    created_by: User | None{on_delete}
    updated_by: User | None{on_delete}
"""


def test_history_replays_after_the_models_drop_on_delete(project: Path) -> None:
    """A revision written while two stamps to `users` declared set_null carries `ondelete='SET NULL'` on both
    keys. The models later drop `on_delete`, and a fresh database replays that revision with today's models. On
    SQL Server the DDL must still leave the clause out, whoever's key it is: two SET NULL keys from one table to
    `users` are refused there (error 1785)."""
    from bast.models import registry

    url = os.environ["DATABASE_URL"]
    (project / "odmodels.py").write_text(STAMPS.format(on_delete=' = field(on_delete="set_null")'))
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]  # the first models are forgotten after
        ok("migration:create", "-m", "initial")
    [first] = _revisions(project)
    assert first.read_text().count("ondelete='SET NULL'") >= 2

    sys.modules.pop("odmodels", None)
    (project / "odmodels.py").write_text(STAMPS.format(on_delete=""))
    ok("migration:run")

    def stamps(conn: Connection) -> list[str | None]:
        keys = [fk for fk in sa_inspect(conn).get_foreign_keys("od_docs") if fk["referred_table"] == "users"]
        return [key.get("options", {}).get("ondelete") for key in keys]

    found = _on_database(url, stamps)
    assert len(found) == 2
    if _database(url) == "mssql":
        assert all(value is None or str(value).upper() == "NO ACTION" for value in found)
