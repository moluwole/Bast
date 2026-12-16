"""`panther migration:create` moves a tenant model's public id from its key per organization to its key across the
whole table, for a database made by an earlier Bast (ticket 17tnw2bu6zd): the revision first checks no id is held
by more than one row, adds the new key before it drops the old one, rolls back, and a second `migration:create`
finds nothing. An id already held in two organizations stops the upgrade, naming the table and column, never the
id. On the test database (SQLite file, or `TEST_DATABASE_URL`).

The project harness is copied from `tests/models/test_table_schema_migrations.py` (a test module is not imported
from another)."""

import asyncio
import importlib
import os
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from click.testing import CliRunner, Result
from sqlalchemy import Connection, MetaData, inspect, pool
from sqlalchemy.ext.asyncio import create_async_engine

from bast import cli
from bast.database import engine as bast_db
from bast.errors import InvalidInput

PROJECT_MODULES = ("twapp", "twmodels", "config", "config.app")

PUBLIC_IDS = {
    "uuid": ("uid: UUID = field(unique=True, default=uuid4, read_only=True)", lambda: uuid4()),
    "str": (
        "uid: str = field(max_length=40, unique=True, read_only=True, default=lambda: uuid4().hex)",
        lambda: uuid4().hex,
    ),
}

MODELS = """
from uuid import UUID, uuid4

from bast import Model, field


class Order(Model):
    {uid}
    note: str = field(max_length=20, default="")

    class Meta:
        public_id = "uid"


class Invoice(Model):
    {uid}

    class Meta:
        public_id = "uid"
"""

APP = """
from bast import Bast, Settings

app = Bast(modules=["twmodels"], settings=Settings())
"""

OLD_KEY = "uq_orders_organization_id_uid"
NEW_KEY = "uq_orders_uid"


def _url(tmp_path: Path) -> str:
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/tablewide.db"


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
        if name != "twmodels":
            sys.modules.pop(name, None)


@pytest.fixture(params=sorted(PUBLIC_IDS))
def kind(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None, kind: str) -> Iterator[Path]:
    url = _url(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text("features = ['database', 'auth', 'organizations']\n")
    (tmp_path / "twmodels.py").write_text(MODELS.format(uid=PUBLIC_IDS[kind][0]))
    (tmp_path / "twapp.py").write_text(APP)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", "tablewide-tests-secret-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "twapp:app")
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
    return sorted((project / "migrations" / "versions").glob("*.py"), key=lambda path: path.stat().st_mtime_ns)


def _run(*steps: tuple[int, Callable[[Any], Any]]) -> list[Any]:
    """Each `(n, step(models))` in a context (a transaction) of its own, in the n-th of two new organizations. A step
    the database refuses gives the refusal's message."""
    from bast._context import context, system
    from bast.organizations import Organization

    async def go() -> list[Any]:
        app = importlib.import_module("twapp").app
        models = importlib.import_module("twmodels")
        try:
            async with context(actor=system("test"), org=None) as ctx:
                organizations = [Organization(name=name, slug=f"{name}-{os.urandom(4).hex()}") for name in ("a", "b")]
                ctx.session.add_all(organizations)
            out: list[Any] = []
            for which, step in steps:
                try:
                    async with context(actor=system("test"), org=organizations[which].id):
                        out.append(await step(models))
                except InvalidInput as exc:
                    out.append(f"refused: {exc}")
            return out
        finally:
            await app.database.engine.dispose()
            bast_db.reset()

    _fresh_app_modules()
    return asyncio.run(go())


def saving(uid: Any, model: str = "Order") -> Callable[[Any], Any]:
    async def step(models: Any) -> str:
        await getattr(models, model)(uid=uid).save()
        return "saved"

    return step


# The initial revision's key as this Bast writes it, and as an earlier one did (per organization).
_TABLEWIDE_KEY = re.compile(r"sa\.UniqueConstraint\('uid', name=op\.f\('uq_(orders|invoices)_uid'\)\)")


def _per_organization_key(found: re.Match[str]) -> str:
    return f"sa.UniqueConstraint('organization_id', 'uid', name=op.f('uq_{found[1]}_organization_id_uid'))"


def _database_made_by_an_earlier_bast(project: Path) -> None:
    """The initial revision, rewritten to make the per-organization key an earlier Bast made, run."""
    ok("migration:create", "-m", "initial")
    [first] = _revisions(project)
    source = first.read_text()
    assert len(_TABLEWIDE_KEY.findall(source)) == 2, source
    first.write_text(_TABLEWIDE_KEY.sub(_per_organization_key, source))
    ok("migration:run")
    assert OLD_KEY in _keys(os.environ["DATABASE_URL"])


def _keys(url: str) -> set[str]:
    """The names of the unique constraints and indexes the database reflects on `orders`."""
    return _keys_of(url, "orders")


def _keys_of(url: str, table: str) -> set[str]:
    """The names of the unique constraints and indexes the database reflects on `table`."""

    def look(conn: Connection) -> set[str]:
        inspector = inspect(conn)
        try:
            names = {str(item["name"]) for item in inspector.get_unique_constraints(table)}
        except NotImplementedError:  # SQL Server: its unique constraints are among its unique indexes
            names = set[str]()
        return names | {str(item["name"]) for item in inspector.get_indexes(table) if item.get("unique")}

    return _on_database(url, look)


def test_the_revision_moves_the_key_and_round_trips(project: Path, kind: str) -> None:
    new_id = PUBLIC_IDS[kind][1]
    url = os.environ["DATABASE_URL"]
    _database_made_by_an_earlier_bast(project)
    assert _run((0, saving(new_id())), (1, saving(new_id()))) == ["saved", "saved"]

    ok("migration:create", "-m", "tablewide")
    [_, second] = _revisions(project)
    source = second.read_text()
    upgrade, downgrade = source.split("def downgrade()")
    assert "Bast: count the public ids in orders.uid held by more than one row" in upgrade
    assert "Bast: count the public ids in invoices.uid held by more than one row" in upgrade
    assert "HAVING COUNT(*) > 1" in upgrade and "UPGRADE.md" in upgrade
    assert "Bast: count" not in downgrade and "Bast: stop" not in downgrade  # the per-organization key it puts back is looser
    assert NEW_KEY in upgrade and OLD_KEY in upgrade
    check, stop = upgrade.index("Bast: count"), upgrade.index("Bast: stop")
    assert check < stop < upgrade.index(NEW_KEY) < upgrade.index(OLD_KEY)  # every check, the stop, add, drop
    assert "from bast" not in source and "import bast" not in source

    ok("migration:run")
    keys = _keys(url)
    assert NEW_KEY in keys and OLD_KEY not in keys
    taken = new_id()
    found = _run((0, saving(taken)), (1, saving(taken)))
    assert found == ["saved", "refused: This Order conflicts with existing data or is missing a required value"]

    ok("migration:rollback")
    keys = _keys(url)
    assert OLD_KEY in keys and NEW_KEY not in keys
    ok("migration:run")
    assert NEW_KEY in _keys(url)
    again = ok("migration:create", "-m", "nothing changed")
    assert "No changes detected" in again.output, [path.read_text() for path in _revisions(project)[2:]]


def test_an_existing_repeat_across_organizations_stops_the_upgrade_naming_the_table(project: Path, kind: str) -> None:
    new_id = PUBLIC_IDS[kind][1]
    url = os.environ["DATABASE_URL"]
    _database_made_by_an_earlier_bast(project)
    taken = new_id()
    assert _run((0, saving(taken)), (1, saving(taken)), (0, saving(new_id()))) == ["saved", "saved", "saved"]

    ok("migration:create", "-m", "tablewide")
    result = invoke("migration:run")
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception  # a clean CLI error, not a traceback
    said = result.output
    lines = said.strip().splitlines()
    assert lines[-2:] == [  # after the warning MySQL and MariaDB get before any DDL
        "Error: orders: 1 public id(s) in column uid are held by more than one row",
        "A public id must be unique across the whole table. See 'Public ids unique across the whole table' in"
        " UPGRADE.md.",
    ], said
    assert "Traceback" not in said
    assert str(taken) not in said and str(taken).replace("-", "") not in said
    keys = _keys(url)
    assert OLD_KEY in keys and NEW_KEY not in keys


def test_every_table_with_a_repeat_is_named_in_one_run(project: Path, kind: str) -> None:
    """Two tables with repeats: one run names both, and neither table's key has moved (on MySQL and MariaDB each
    DDL statement commits, so every check comes before any change)."""
    new_id = PUBLIC_IDS[kind][1]
    url = os.environ["DATABASE_URL"]
    _database_made_by_an_earlier_bast(project)
    order, invoice = new_id(), new_id()
    steps = ((0, saving(order)), (1, saving(order)), (0, saving(invoice, "Invoice")), (1, saving(invoice, "Invoice")))
    assert _run(*steps) == ["saved"] * 4

    ok("migration:create", "-m", "tablewide")
    result = invoke("migration:run")
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit), (result.output, result.exception)
    said = result.output
    lines = said.strip().splitlines()
    named = sorted(line.removeprefix("Error: ") for line in lines[-3:-1])  # in the revision's order of tables
    assert named == [
        "invoices: 1 public id(s) in column uid are held by more than one row",
        "orders: 1 public id(s) in column uid are held by more than one row",
    ], said
    assert "UPGRADE.md" in lines[-1] and "Traceback" not in said
    for taken in (order, invoice):
        assert str(taken) not in said and str(taken).replace("-", "") not in said
    keys = _keys(url)
    assert OLD_KEY in keys and NEW_KEY not in keys
    assert "uq_invoices_organization_id_uid" in _keys_of(url, "invoices")
