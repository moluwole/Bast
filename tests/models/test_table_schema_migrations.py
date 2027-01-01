"""`panther migration:create` writes a model's `Meta.indexes`, `checks` and `triggers` once (ticket 17tnw2bu3a6):
the second `migration:create` with no model change finds nothing, an `external` index made by hand is never dropped,
the database refuses a duplicate or out-of-range row, and the trigger survives. On the test database (SQLite file,
or `TEST_DATABASE_URL`); where a database has no partial or expression indexes the model uses the form it has, and
the refused form fails the revision with the reason."""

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
from sqlalchemy.ext.asyncio import create_async_engine

from bast import cli
from bast.database import engine as bast_db
from bast.errors import InvalidInput

PROJECT_MODULES = ("tsapp", "tsmodels", "config", "config.app")

# The form of the done-when index each database has: (columns, where).
INDEX_FORMS: dict[str, str] = {
    "postgresql": 'Index(Lower("name"), unique=True, where="is_deleted = false")',
    "sqlite": 'Index(Lower("name"), unique=True, where="is_deleted = 0")',
    "mysql": 'Index(Lower("name"), unique=True)',
    "mariadb": 'Index("name", unique=True)',
    "mssql": 'Index("name", unique=True, where="is_deleted = 0")',
}
PARTIAL = {"postgresql", "sqlite", "mssql"}
LOWER = {"postgresql", "sqlite", "mysql"}

TRIGGER = """
Trigger(
    "ledger_entries_append_only",
    create={
        "postgresql": [
            "CREATE FUNCTION ledger_entries_append_only() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
            "RAISE EXCEPTION 'ledger_entries is append-only' USING ERRCODE = 'restrict_violation'; END $$",
            "CREATE TRIGGER ledger_entries_append_only BEFORE UPDATE ON ledger_entries "
            "FOR EACH ROW EXECUTE FUNCTION ledger_entries_append_only()",
        ],
        "sqlite": "CREATE TRIGGER ledger_entries_append_only BEFORE UPDATE ON ledger_entries "
        "BEGIN SELECT RAISE(ABORT, 'ledger_entries is append-only'); END",
        "mysql": "CREATE TRIGGER ledger_entries_append_only BEFORE UPDATE ON ledger_entries FOR EACH ROW "
        "SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'ledger_entries is append-only'",
        "mariadb": "CREATE TRIGGER ledger_entries_append_only BEFORE UPDATE ON ledger_entries FOR EACH ROW "
        "SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'ledger_entries is append-only'",
        "mssql": "CREATE TRIGGER ledger_entries_append_only ON ledger_entries INSTEAD OF UPDATE AS "
        "THROW 50000, 'ledger_entries is append-only', 1;",
    },
    drop={
        "postgresql": [
            "DROP TRIGGER ledger_entries_append_only ON ledger_entries",
            "DROP FUNCTION ledger_entries_append_only()",
        ],
        "sqlite": "DROP TRIGGER ledger_entries_append_only",
        "mysql": "DROP TRIGGER ledger_entries_append_only",
        "mariadb": "DROP TRIGGER ledger_entries_append_only",
        "mssql": "DROP TRIGGER ledger_entries_append_only",
    },
)
"""

MODELS = """
from bast import Check, Index, Lower, Model, Trigger, field


class Product(Model):
    name: str = field(max_length=200)
    rate: int = 0
    is_deleted: bool = False
    code: str | None = field(max_length={length}, default=None){product_extra}

    class Meta:
        indexes = [{index}]
        checks = [Check("rate >= 0 AND rate <= 100", name="rate_range"){product_checks}]
        external = ["ix_products_by_hand"]


class LedgerEntry(Model):
    amount: int
    memo: str | None = field(max_length={length}, default=None)

    class Meta:
        triggers = [{trigger}]
        checks = [{ledger_checks}]
"""

# The second version of the models: a longer column on each table (on SQLite, a rebuild of each), a check more on
# each (on SQLite, Bast's own rebuild of each), and a new indexed column (the downgrade drops both).
SECOND = {
    "length": 40,
    "product_extra": '\n    batch: str | None = field(max_length=20, default=None, index=True)',
    "product_checks": ', Check("rate <> 50", name="rate_not_fifty")',
    "ledger_checks": 'Check("amount >= 0", name="amount_positive")',
}

APP = """
from bast import Bast, Settings

app = Bast(modules=["tsmodels"], settings=Settings())
"""


def _url(tmp_path: Path) -> str:
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/schema.db"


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
    for name in ("ledger_entries_append_only",):
        if conn.dialect.name == "postgresql":
            conn.execute(text(f"DROP FUNCTION IF EXISTS {name}() CASCADE"))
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
        if name != "tsmodels":
            sys.modules.pop(name, None)


def _write_models(project: Path, index: str, **version: Any) -> None:
    values = {"length": 20, "product_checks": "", "ledger_checks": "", "product_extra": ""} | version
    (project / "tsmodels.py").write_text(MODELS.format(index=index, trigger=TRIGGER.strip(), **values))


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> Iterator[Path]:
    url = _url(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text("features = ['database', 'auth', 'organizations']\n")
    _write_models(tmp_path, INDEX_FORMS[_database(url)])
    (tmp_path / "tsapp.py").write_text(APP)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", "table-schema-tests-secret-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "tsapp:app")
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


def _run(*steps: Callable[[Any, Any], Any] | tuple[int, Callable[[Any, Any], Any]]) -> list[Any]:
    """Each `step(Product, LedgerEntry)` in a context (a transaction) of its own, against the project's app, in the
    first of two new organizations (or, for `(n, step)`, the n-th). A step the database refuses gives the refusal's
    message."""
    from bast._context import context, system
    from bast.organizations import Organization

    async def go() -> list[Any]:
        app = importlib.import_module("tsapp").app
        models = importlib.import_module("tsmodels")
        try:
            async with context(actor=system("test"), org=None) as ctx:
                organizations = [Organization(name=name, slug=f"{name}-{os.urandom(4).hex()}") for name in ("a", "b")]
                ctx.session.add_all(organizations)
            out: list[Any] = []
            for item in steps:
                which, step = item if isinstance(item, tuple) else (0, item)
                try:
                    async with context(actor=system("test"), org=organizations[which].id):
                        out.append(await step(models.Product, models.LedgerEntry))
                except InvalidInput as exc:
                    out.append(f"refused: {exc}")
            return out
        finally:
            await app.database.engine.dispose()
            bast_db.reset()

    _fresh_app_modules()
    return asyncio.run(go())


def test_autogenerate_writes_the_schema_once_and_the_database_keeps_it(project: Path) -> None:
    database = _database(os.environ["DATABASE_URL"])
    ok("migration:create", "-m", "initial")
    [first] = _revisions(project)
    source = first.read_text()
    assert "# Bast: create index" in source
    assert "# Bast: add check ck_products_rate_range on products" in source
    assert "# Bast: create trigger ledger_entries_append_only on ledger_entries" in source
    assert "from bast" not in source and "import bast" not in source  # a revision imports nothing from Bast
    ok("migration:run")

    # An index made by hand and named in Meta.external.
    _on_database(os.environ["DATABASE_URL"], lambda conn: conn.execute(text("CREATE INDEX ix_products_by_hand ON products (rate)")))
    again = ok("migration:create", "-m", "nothing changed")
    assert "No changes detected" in again.output, [path.read_text() for path in _revisions(project)[1:]]
    assert _revisions(project) == [first]

    def saving(**values: Any) -> Callable[[Any, Any], Any]:
        async def step(product: Any, ledger: Any) -> str:
            await product(**values).save()
            return "saved"

        return step

    async def ledger_entry(product: Any, ledger: Any) -> str:
        await ledger(amount=5).save()
        return "saved"

    found = _run(
        saving(name="Widget"),
        saving(name="WIDGET" if database in LOWER else "Widget"),
        saving(name="Gadget", rate=101),
        saving(name="Gadget", rate=100),
        saving(name="Widget", is_deleted=True),
        ledger_entry,
    )
    refused = "refused: This Product conflicts with existing data or is missing a required value"
    assert found[:4] == ["saved", refused, refused, "saved"]
    assert found[4] == ("saved" if database in PARTIAL else refused)  # only live rows are unique where it can say so
    assert found[5] == "saved"

    with pytest.raises(Exception, match="append-only"):  # each database's own error class
        _on_database(os.environ["DATABASE_URL"], lambda conn: conn.execute(text("UPDATE ledger_entries SET amount = 6")))

    ok("migration:rollback")
    assert _left_behind(os.environ["DATABASE_URL"]) == []


def _left_behind(url: str) -> list[str]:
    """The models' tables, and on PostgreSQL the trigger's function, the database still has."""

    def look(conn: Connection) -> list[str]:
        metadata = MetaData()
        metadata.reflect(conn)
        found = sorted({"products", "ledger_entries"} & set(metadata.tables))
        if conn.dialect.name == "postgresql":
            found += [str(row[0]) for row in conn.execute(text("SELECT proname FROM pg_proc WHERE proname = 'ledger_entries_append_only'"))]
        return found

    return _on_database(url, look)


def _schema_objects(url: str) -> set[str]:
    """The names of the models' indexes and triggers the database has (Bast's own catalog queries)."""
    from bast.models.ddl import trigger_names
    from bast.models.migrate import _INDEX_NAMES, _names  # pyright: ignore[reportPrivateUsage]

    def look(conn: Connection) -> set[str]:
        found: set[str] = set()
        for table in ("products", "ledger_entries"):
            found |= _names(conn, _INDEX_NAMES, table) | trigger_names(conn, table)
        return found

    return _on_database(url, look)


def test_a_later_revision_keeps_the_indexes_and_triggers_and_rolls_back(project: Path) -> None:
    from bast.models import registry

    url = os.environ["DATABASE_URL"]
    database = _database(url)
    index = INDEX_FORMS[database]
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]  # the first models are forgotten after
        ok("migration:create", "-m", "initial")
        ok("migration:run")
    kept = _schema_objects(url)
    assert "ledger_entries_append_only" in kept

    sys.modules.pop("tsmodels", None)
    _write_models(project, index, **SECOND)
    second = ok("migration:create", "-m", "longer codes and more checks")
    assert "No changes detected" not in second.output
    ok("migration:run")
    assert kept <= _schema_objects(url)  # a rebuild of the table lost nothing
    again = ok("migration:create", "-m", "nothing changed")
    assert "No changes detected" in again.output, [path.read_text() for path in _revisions(project)[2:]]

    async def ledger_entry(product: Any, ledger: Any) -> str:
        await ledger(amount=5).save()
        return "saved"

    async def fifty(product: Any, ledger: Any) -> str:
        await product(name="Fifty", rate=50).save()
        return "saved"

    found = _run(ledger_entry, fifty)
    assert found == ["saved", "refused: This Product conflicts with existing data or is missing a required value"]
    with pytest.raises(Exception, match="append-only"):
        _on_database(url, lambda conn: conn.execute(text("UPDATE ledger_entries SET amount = 6")))

    for path in _revisions(project)[2:]:
        path.unlink()
    assert "ix_products_batch" in _schema_objects(url)
    ok("migration:rollback")
    after = _schema_objects(url)
    assert kept <= after  # and the downgrade's rebuild lost nothing either
    assert "ix_products_batch" not in after  # nor put back what the downgrade drops
    ok("migration:rollback")
    assert _left_behind(url) == []


def test_a_tenant_index_is_unique_within_each_organization(project: Path) -> None:
    database = _database(os.environ["DATABASE_URL"])
    ok("migration:create", "-m", "initial")
    ok("migration:run")

    def saving(name: str) -> Callable[[Any, Any], Any]:
        async def step(product: Any, ledger: Any) -> str:
            await product(name=name).save()
            return "saved"

        return step

    other = "widget" if database in LOWER else "Widget"
    found = _run((0, saving("Widget")), (1, saving(other)), (0, saving(other)))
    assert found == ["saved", "saved", "refused: This Product conflicts with existing data or is missing a required value"]


def test_a_trigger_refusal_is_a_client_error_where_the_database_says_so(project: Path) -> None:
    if _database(os.environ["DATABASE_URL"]) not in ("postgresql", "sqlite"):
        pytest.skip("MySQL's SIGNAL and SQL Server's THROW are not refusals Bast can tell apart (documented)")
    ok("migration:create", "-m", "initial")
    ok("migration:run")

    async def add_entry(product: Any, ledger: Any) -> str:
        await ledger(amount=5).save()
        return "saved"

    async def edit_entry(product: Any, ledger: Any) -> str:
        [entry] = await ledger.query().get()
        entry.amount = 6
        await entry.save()
        return "saved"

    async def amounts(product: Any, ledger: Any) -> list[int]:
        return [entry.amount for entry in await ledger.query().get()]

    found = _run(add_entry, edit_entry, amounts)
    assert found == ["saved", "refused: This LedgerEntry conflicts with existing data or is missing a required value", [5]]


@pytest.mark.parametrize("database", ["mysql", "mariadb"])
def test_a_partial_unique_index_is_refused_where_the_database_has_none(project: Path, database: str) -> None:
    if _database(os.environ["DATABASE_URL"]) != database:
        pytest.skip(f"runs on {database}")
    _write_models(project, 'Index("name", unique=True, where="is_deleted = 0")')
    ok("migration:create", "-m", "initial")
    result = invoke("migration:run")
    assert result.exit_code != 0
    assert "has no partial indexes" in (result.output + str(result.exception))
