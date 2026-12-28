"""An append-only model (`bast.AppendOnly`, 17tnw2bwru7) through `migration:create`, `migration:run` and
`migration:rollback`: its triggers come with the table, or later when a model becomes append-only; survive a change of
the table; and go, with a warning, when the model stops being append-only or is deleted. A rollback of that puts them
back. On the test database (SQLite file, or `TEST_DATABASE_URL`)."""

import asyncio
import os
import re
import sys
import textwrap
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner
from sqlalchemy import Connection, MetaData, pool, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from bast import cli
from bast.database import engine as bast_db
from bast.models import registry
from bast.models.ddl import trigger_names

PROJECT_MODULES = ("aoapp", "aomodels", "config", "config.app")
APP = """
from bast import Bast, Settings

app = Bast(modules=["aomodels"], settings=Settings())
"""
MODELS = """
from bast import AppendOnly, Model, Trigger, field


class Entry({base}):
    code: str = field(max_length={length})

    class Meta:
        table = "order"  # a reserved word: every statement must quote it
        global_model = True{meta}


class Keeper(Model):
    name: str = field(max_length=20)

    class Meta:
        global_model = True
"""
NAMES = {"order_bast_no_update", "order_bast_no_delete"}
OWN_TRIGGER = """
        triggers = [Trigger(
            "order_own",
            create={
                "sqlite": "CREATE TRIGGER order_own BEFORE UPDATE ON \\"order\\" BEGIN SELECT 1; END",
                "postgresql": [
                    "CREATE FUNCTION order_own() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$",
                    "CREATE TRIGGER order_own BEFORE UPDATE ON \\"order\\" FOR EACH ROW EXECUTE FUNCTION order_own()",
                ],
                "mysql": "CREATE TRIGGER order_own BEFORE UPDATE ON `order` FOR EACH ROW SET NEW.code = NEW.code",
                "mariadb": "CREATE TRIGGER order_own BEFORE UPDATE ON `order` FOR EACH ROW SET NEW.code = NEW.code",
                "mssql": "CREATE TRIGGER order_own ON [order] AFTER INSERT AS SET NOCOUNT ON",
            },
            drop={
                "sqlite": "DROP TRIGGER order_own",
                "postgresql": "DROP FUNCTION order_own() CASCADE",
                "mysql": "DROP TRIGGER order_own",
                "mariadb": "DROP TRIGGER order_own",
                "mssql": "DROP TRIGGER order_own",
            },
        )]"""


def _on_database[T](work: Callable[[Connection], T]) -> T:
    async def go() -> T:
        engine = create_async_engine(os.environ["DATABASE_URL"], poolclass=pool.NullPool)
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
    if conn.dialect.name == "postgresql":  # DROP TABLE leaves a trigger's function behind
        for function in ("order_bast_append_only", "order_own"):
            conn.execute(text(f"DROP FUNCTION IF EXISTS {function}()"))


def _purge() -> None:
    for name in PROJECT_MODULES:
        sys.modules.pop(name, None)


def _write(project: Path, base: str = "AppendOnly", *, length: int = 20, meta: str = "") -> None:
    (project / "aomodels.py").write_text(MODELS.format(base=base, length=length, meta=meta))


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> Iterator[Path]:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text("features = ['database']\n")
    (tmp_path / "aoapp.py").write_text(APP)
    _write(tmp_path)
    monkeypatch.chdir(tmp_path)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/append_only.db"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", "append-only-migration-tests-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "aoapp:app")
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    _purge()
    _on_database(_drop_everything)
    try:
        yield tmp_path
    finally:
        _purge()
        bast_db.reset()
        _on_database(_drop_everything)


def ok(*args: str) -> str:
    _purge()
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]  # each command declares the models anew
        result = CliRunner().invoke(cli.main, list(args))
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


def _migrate(message: str, *options: str) -> list[str]:
    """`migration:create` and `migration:run`; the warnings about append-only the first gave."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        output = ok("migration:create", "-m", message, *options)
    assert "No changes detected" not in output
    ok("migration:run")
    return [str(w.message) for w in caught if "append-only" in str(w.message)]


def _nothing_left() -> bool:
    return "No changes detected" in ok("migration:create", "-m", "nothing")


def _newest(project: Path) -> str:
    return max((project / "migrations" / "versions").glob("*.py"), key=lambda path: path.stat().st_mtime_ns).read_text()


def _triggers() -> set[str]:
    return _on_database(lambda conn: trigger_names(conn, "order"))


def _function_exists() -> bool:
    def look(conn: Connection) -> bool:
        if conn.dialect.name != "postgresql":
            return False
        return bool(conn.execute(text("SELECT 1 FROM pg_proc WHERE proname = 'order_bast_append_only'")).first())

    return _on_database(look)


def _quoted(conn: Connection) -> str:
    return conn.dialect.identifier_preparer.quote("order")


def _insert(code: str = "a") -> None:
    _on_database(
        lambda conn: conn.execute(
            text(
                f"INSERT INTO {_quoted(conn)} (code, created_at, updated_at) "
                "VALUES (:code, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"code": code},
        )
    )


def _refuses(statement: str) -> bool:
    try:
        _on_database(lambda conn: conn.execute(text(statement.format(table=_quoted(conn)))))
    except DBAPIError as exc:
        assert "order is append-only" in str(exc)
        return True
    return False


def _protected() -> bool:
    """Whether the table, which holds a row, refuses both a change and a delete."""
    refused = (_refuses("UPDATE {table} SET code = 'x'"), _refuses("DELETE FROM {table}"))
    assert refused[0] == refused[1], refused
    return refused[0]


def test_a_new_model_gets_its_triggers_with_its_table(project: Path) -> None:
    assert _migrate("initial") == []
    source = _newest(project)
    assert "import bast" not in source and "from bast" not in source
    _insert()
    assert _protected()
    assert _nothing_left()
    ok("migration:rollback")
    assert not _function_exists()
    ok("migration:run")
    _insert()
    assert _protected()


def test_a_model_becomes_append_only_and_stops_being_it(project: Path) -> None:
    _write(project, "Model")
    _migrate("initial")
    _insert()
    assert not _refuses("UPDATE {table} SET code = 'b'")

    _write(project)
    assert _migrate("append-only") == []
    assert _protected()
    assert _nothing_left()

    _write(project, "Model")
    [warning] = _migrate("no longer")
    assert "Entry is no longer append-only" in warning and "order_bast_no_update" in warning
    assert "saved rows can be changed and deleted once" in warning
    assert _triggers() == set() and not _function_exists()
    assert not _refuses("UPDATE {table} SET code = 'c'")
    assert _nothing_left()

    ok("migration:rollback")
    assert _protected()
    ok("migration:rollback")
    assert _triggers() == set() and not _function_exists()


def test_a_change_of_the_table_keeps_the_triggers(project: Path) -> None:
    _migrate("initial")
    _insert()
    _write(project, length=40)
    assert _migrate("a longer code") == []  # on SQLite, a rebuild of the table
    assert NAMES <= _triggers()
    assert _protected()
    ok("migration:rollback")
    assert NAMES <= _triggers()
    assert _protected()


def test_a_deleted_model_takes_its_triggers_along(project: Path) -> None:
    _migrate("initial")
    source = (project / "aomodels.py").read_text()
    (project / "aomodels.py").write_text(source[: source.index("class Entry")] + source[source.index("class Keeper") :])
    _migrate("no entries", "--allow-drop-tables")
    assert not _function_exists()
    ok("migration:rollback")
    _insert()
    assert _protected()


def test_the_apps_own_trigger_stays_when_the_model_stops_being_append_only(project: Path) -> None:
    _write(project, meta=OWN_TRIGGER)
    _migrate("initial")
    assert NAMES | {"order_own"} <= _triggers()
    _write(project, "Model", meta=OWN_TRIGGER)
    _migrate("no longer")
    assert _triggers() == {"order_own"}


def test_external_keeps_them(project: Path) -> None:
    _migrate("initial")
    names = [*sorted(NAMES), "order_bast_no_replace"]
    _write(project, "Model", meta=f"\n        external = {names!r}")
    assert _nothing_left()
    assert NAMES <= _triggers()


def test_external_keeps_one_of_them(project: Path) -> None:
    """The other's drop leaves it working (on PostgreSQL the two share a function)."""
    _migrate("initial")
    _insert()
    _write(project, "Model", meta="\n        external = ['order_bast_no_delete']")
    [warning] = _migrate("changes are fine now")
    assert "order_bast_no_update" in warning and "order_bast_no_delete" not in warning
    assert "saved rows can be changed once" in warning
    assert _refuses("DELETE FROM {table}")
    assert not _refuses("UPDATE {table} SET code = 'b'")


def _add_revision(project: Path, body: str) -> Path:
    """A hand-written revision after the newest one, whose `upgrade` runs `body` (lines, unindented)."""
    versions = project / "migrations" / "versions"
    down = re.search(r"^revision(?:: str)? = ['\"](\w+)['\"]", _newest(project), re.MULTILINE)
    assert down is not None
    path = versions / "correct_the_codes.py"
    path.write_text(
        "from alembic import op\n\nfrom bast import append_only_lifted\n\n"
        f"revision = 'c0rrect'\ndown_revision = {down.group(1)!r}\nbranch_labels = None\ndepends_on = None\n\n\n"
        "def upgrade() -> None:\n" + textwrap.indent(body, "    ") + "\n\ndef downgrade() -> None:\n    pass\n"
    )
    return path


CORRECTION = """
quoted = op.get_bind().dialect.identifier_preparer.quote("order")
with append_only_lifted(op.get_bind(), "order"):
    op.execute(f"UPDATE {quoted} SET code = 'right'")
"""


def test_a_migration_corrects_saved_rows(project: Path) -> None:
    _migrate("initial")
    _insert("wrong")
    _add_revision(project, CORRECTION)
    ok("migration:run")
    assert _on_database(lambda conn: conn.execute(text(f"SELECT code FROM {_quoted(conn)}")).scalar_one()) == "right"
    assert _protected()


FILL = """
    with append_only_lifted(op.get_bind(), "order"):
        op.execute(sa.text(f"UPDATE {op.get_bind().dialect.identifier_preparer.quote('order')} SET currency = 'NGN'"))
        with op.batch_alter_table("order") as table:
            table.alter_column("currency", existing_type=TYPE, nullable=False)

"""


def test_a_required_column_is_added_to_a_table_with_rows(project: Path) -> None:
    """The recipe of docs/how-to/append-only.md: on SQLite requiring the column rebuilds the table, in the block."""
    _migrate("initial")
    _insert()
    models = project / "aomodels.py"
    models.write_text(models.read_text().replace("\n    class Meta:", "    currency: str = field(max_length=3)\n\n    class Meta:", 1))
    output = ok("migration:create", "-m", "currency")
    assert "order.currency" in output and "inside append_only_lifted" in output

    path = max((project / "migrations" / "versions").glob("*.py"), key=lambda path: path.stat().st_mtime_ns)
    source = path.read_text().replace("nullable=False", "nullable=True", 1)
    column = re.search(r"sa\.Column\('currency', (.*), nullable=True\)", source)  # its type, as Bast wrote it
    assert column is not None
    fill = FILL.replace("TYPE", column.group(1))
    source = source.replace("\nfrom alembic import op\n", "\nfrom alembic import op\nfrom bast import append_only_lifted\n", 1)
    end = source.find("    # Bast: on SQLite, restore")
    if end < 0:
        end = source.index("    # ### end Alembic commands")
    path.write_text(source[:end] + fill + source[end:])
    ok("migration:run")
    assert _on_database(lambda conn: conn.execute(text(f"SELECT currency FROM {_quoted(conn)}")).scalar_one()) == "NGN"
    assert _protected()
    assert _nothing_left()


def test_a_migration_that_fails_in_the_block_can_be_run_again(project: Path) -> None:
    _migrate("initial")
    _insert("wrong")
    path = _add_revision(project, CORRECTION + "    raise RuntimeError('stopped')\n")
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        _purge()
        assert CliRunner().invoke(cli.main, ["migration:run"]).exit_code != 0
    assert _on_database(lambda conn: conn.execute(text(f"SELECT code FROM {_quoted(conn)}")).scalar_one()) == "wrong"
    assert _protected()
    path.unlink()
    _add_revision(project, CORRECTION)
    ok("migration:run")
    assert _on_database(lambda conn: conn.execute(text(f"SELECT code FROM {_quoted(conn)}")).scalar_one()) == "right"
    assert _protected()


def test_a_trigger_missing_on_one_server_is_put_back(project: Path) -> None:
    """After a revision's lift was cut off on MySQL: the revision `migration:create` writes there runs on a server that
    still has the triggers too."""
    _migrate("initial")
    _insert()

    def drop(conn: Connection) -> None:
        on = f" ON {_quoted(conn)}" if conn.dialect.name == "postgresql" else ""
        conn.execute(text(f"DROP TRIGGER order_bast_no_delete{on}"))

    _on_database(drop)
    _migrate("put it back")
    assert _protected()
    ok("migration:rollback")  # takes back the one it made, and only that one
    assert _refuses("UPDATE {table} SET code = 'x'")
    assert "order_bast_no_delete" not in _triggers()
    from bast.models.append_only import append_only_triggers
    from bast.models.table_schema import statements

    def create(conn: Connection) -> None:  # the server that never lost it
        for trigger in append_only_triggers("order"):
            for statement in statements("test", trigger.create, "create")[conn.dialect.name]:
                conn.exec_driver_sql(statement)

    _on_database(create)
    ok("migration:run")
    assert _protected()
