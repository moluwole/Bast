"""`compare_table_schema`, the autogenerate step for a model's `Meta` schema, on SQLite in memory: what it adds,
drops and leaves alone, by name (ticket 17tnw2bu3a6). The full round trip on every database is
tests/models/test_table_schema_migrations.py."""

from typing import Any

import pytest
import sqlalchemy as sa
from alembic.autogenerate import produce_migrations
from alembic.migration import MigrationContext
from alembic.operations import ops

from bast import Check, Index, Model, Trigger, field
from bast.models import registry
from bast.models.migrate import SchemaObjectOp, compare_type, render_item

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

TRIGGER = Trigger("dials_no_update", create="CREATE TRIGGER dials_no_update BEFORE UPDATE ON dials BEGIN SELECT RAISE(ABORT, 'no'); END", drop="DROP TRIGGER dials_no_update")


@pytest.fixture
def dial() -> Any:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Dial(Model):
            code: str = field(max_length=20)
            level: int = 0

            class Meta:
                global_model = True
                indexes = [Index("code", "level", unique=True)]
                checks = [Check("level >= 0", name="level_positive")]
                triggers = [TRIGGER]
                external = ["ix_dials_by_hand", "ck_dials_by_hand"]

        registry.configure(features=frozenset({"database"}))
        yield Dial


def _ops(conn: sa.Connection) -> list[Any]:
    context = MigrationContext.configure(
        conn, opts={"compare_type": compare_type, "render_item": render_item, "target_metadata": registry.metadata}
    )
    upgrade = produce_migrations(context, registry.metadata).upgrade_ops
    assert upgrade is not None
    return [op for op in upgrade.ops if getattr(op, "table_name", getattr(op, "table", None)) == "dials"]


def _schema_ops(found: list[Any]) -> list[tuple[str, str, str]]:
    return [(op.action, op.kind, op.name) for op in found if isinstance(op, SchemaObjectOp)]


def test_a_new_table_gets_every_object_after_it(dial: Any) -> None:
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn:
        found = _ops(conn)
    [create] = [op for op in found if isinstance(op, ops.CreateTableOp)]
    assert not [item for item in create.columns if isinstance(item, sa.CheckConstraint)]  # added after, per database
    assert _schema_ops(found) == [
        ("add", "check", "ck_dials_level_positive"),
        ("create", "index", "uq_dials_code_level"),
        ("create", "trigger", "dials_no_update"),
    ]
    assert not [op for op in found if isinstance(op, ops.ModifyTableOps)]  # Alembic's own index op is taken out


def test_nothing_changes_once_the_table_has_them(dial: Any) -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        registry.metadata.create_all(conn, tables=[registry.metadata.tables["dials"]])
    with engine.connect() as conn:
        assert _ops(conn) == []


def test_external_names_and_undeclared_triggers_are_left_alone_and_a_dropped_check_goes(dial: Any) -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        registry.metadata.create_all(conn, tables=[registry.metadata.tables["dials"]])
        conn.exec_driver_sql("CREATE INDEX ix_dials_by_hand ON dials (level)")
        conn.exec_driver_sql("CREATE INDEX ix_dials_stray ON dials (code)")
        conn.exec_driver_sql("CREATE TRIGGER dials_hand_made BEFORE DELETE ON dials BEGIN SELECT 1; END")
    # A check that was declared once and no longer is, and one made by hand: rebuild the table with both.
    with engine.begin() as conn:
        sql = conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE name = 'dials'").scalar_one()
        conn.exec_driver_sql("PRAGMA writable_schema = ON")
        extra = ", CONSTRAINT ck_dials_retired CHECK (level < 1000), CONSTRAINT ck_dials_by_hand CHECK (level < 2000))"
        conn.exec_driver_sql(
            "UPDATE sqlite_master SET sql = ? WHERE name = 'dials'", (sql.rstrip().removesuffix(")") + extra,)
        )
        conn.exec_driver_sql("PRAGMA writable_schema = OFF")
    with engine.connect() as conn:
        found = _ops(conn)
    assert _schema_ops(found) == [("drop", "check", "ck_dials_retired")]
    dropped = [inner.index_name for op in found if isinstance(op, ops.ModifyTableOps) for inner in op.ops]
    assert dropped == ["ix_dials_stray"]  # an undeclared index Bast does not know is Alembic's to drop


def test_a_reflected_check_whose_name_is_not_an_identifier_is_left_alone_with_a_warning(dial: Any) -> None:
    # A name from the database's catalog reaches the revision's code; one that is not a plain identifier (here,
    # one with a newline) could end a comment line and run as code, so autogenerate does not touch it.
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        registry.metadata.create_all(conn, tables=[registry.metadata.tables["dials"]])
        sql = conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE name = 'dials'").scalar_one()
        conn.exec_driver_sql("PRAGMA writable_schema = ON")
        extra = ', CONSTRAINT "ck_dials_x\nraise SystemExit" CHECK (level < 1000))'
        conn.exec_driver_sql(
            "UPDATE sqlite_master SET sql = ? WHERE name = 'dials'", (sql.rstrip().removesuffix(")") + extra,)
        )
        conn.exec_driver_sql("PRAGMA writable_schema = OFF")
    with engine.connect() as conn, pytest.warns(UserWarning, match="not a plain name"):
        found = _ops(conn)
    assert _schema_ops(found) == []


def test_a_rendered_revision_keeps_every_name_inside_a_comment_or_a_string() -> None:
    from bast.models.migrate import _reflected_check_drop, _render_schema_object  # pyright: ignore[reportPrivateUsage]

    op = _reflected_check_drop("dials", "postgresql", "ck_dials_x\nraise SystemExit", "level < 1000")
    for rendered in (op, op.reverse()):
        lines = "\n".join(_render_schema_object(None, rendered)).splitlines()
        assert not [line for line in lines if line.lstrip().startswith("raise SystemExit")]


def _rebuild_with(conn: sa.Connection, extra: str) -> None:
    """Give the `dials` table more table-level SQL (constraints), as an older revision or a hand could have."""
    sql = conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE name = 'dials'").scalar_one()
    conn.exec_driver_sql("PRAGMA writable_schema = ON")
    conn.exec_driver_sql("UPDATE sqlite_master SET sql = ? WHERE name = 'dials'", (sql.rstrip().removesuffix(")") + extra,))
    conn.exec_driver_sql("PRAGMA writable_schema = OFF")


def test_a_retired_check_is_dropped_on_every_database_and_put_back_on_this_one(dial: Any) -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        registry.metadata.create_all(conn, tables=[registry.metadata.tables["dials"]])
        _rebuild_with(conn, ", CONSTRAINT ck_dials_retired CHECK (level < 1000))")
    with engine.connect() as conn:
        [drop] = [op for op in _ops(conn) if isinstance(op, SchemaObjectOp)]
    assert drop.refused == {}
    assert set(drop.sql) == {"postgresql", "mysql", "mariadb", "mssql"} and drop.sqlite_check == ("drop", None)
    assert drop.sql["mysql"] == ("ALTER TABLE dials DROP CHECK ck_dials_retired",)
    assert drop.sql["mssql"] == ("ALTER TABLE dials DROP CONSTRAINT ck_dials_retired",)
    put_back = drop.reverse()
    assert put_back.sqlite_check == ("add", "level < 1000")
    assert set(put_back.refused) == {"postgresql", "mysql", "mariadb", "mssql"}


@pytest.mark.filterwarnings("ignore:Skipped unsupported reflection of expression-based index")
def test_an_expression_index_the_models_no_longer_declare_is_dropped(dial: Any) -> None:
    # Alembic cannot read an expression index on SQLite (or MySQL), so it would never drop a renamed or removed one.
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        registry.metadata.create_all(conn, tables=[registry.metadata.tables["dials"]])
        conn.exec_driver_sql("CREATE UNIQUE INDEX uq_dials_lower_code ON dials (lower(code))")
        conn.exec_driver_sql("CREATE INDEX by_hand_lower ON dials (lower(code))")  # not named like Bast's: left alone
    with engine.connect() as conn, pytest.warns(UserWarning) as warned:
        found = _ops(conn)
    # Dropping a unique rule nobody declared should not pass unnoticed: autogenerate says so.
    assert [str(w.message) for w in warned if "drops it" in str(w.message)] == [
        "dials: the database has index 'uq_dials_lower_code', which no model declares and Alembic cannot read: "
        "this revision drops it (name it in Meta.external to keep it)"
    ]
    [drop] = [op for op in found if isinstance(op, SchemaObjectOp)]
    assert (drop.action, drop.kind, drop.name) == ("drop", "index", "uq_dials_lower_code")
    assert drop.sql["sqlite"] == ("DROP INDEX uq_dials_lower_code",)
    assert drop.sql["mysql"] == ("DROP INDEX uq_dials_lower_code ON dials",)
    assert drop.reverse().sql == {"sqlite": ("CREATE UNIQUE INDEX uq_dials_lower_code ON dials (lower(code))",)}


def test_definitions_are_compared_by_name_only(dial: Any) -> None:
    # The documented rule: to change a check's SQL, rename it.
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        registry.metadata.create_all(conn, tables=[registry.metadata.tables["dials"]])
        sql = conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE name = 'dials'").scalar_one()
        assert "level >= 0" in sql
        conn.exec_driver_sql("PRAGMA writable_schema = ON")
        conn.exec_driver_sql("UPDATE sqlite_master SET sql = ? WHERE name = 'dials'", (sql.replace("level >= 0", "level >= 5"),))
        conn.exec_driver_sql("PRAGMA writable_schema = OFF")
    with engine.connect() as conn:
        assert _ops(conn) == []


def test_a_table_the_apps_include_object_leaves_out_gets_nothing(dial: Any) -> None:
    def include_object(item: Any, name: Any, type_: str, reflected: bool, compare_to: Any) -> bool:
        return not (type_ == "table" and name == "dials")

    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE dials (id INTEGER PRIMARY KEY)")
    with engine.connect() as conn:
        context = MigrationContext.configure(
            conn, opts={"compare_type": compare_type, "include_object": include_object, "target_metadata": registry.metadata}
        )
        upgrade = produce_migrations(context, registry.metadata).upgrade_ops
    assert upgrade is not None
    assert [op for op in upgrade.ops if isinstance(op, SchemaObjectOp)] == []


@pytest.mark.filterwarnings("ignore:Skipped unsupported reflection of expression-based index")
def test_an_unread_index_whose_name_is_not_an_identifier_is_left_alone_with_a_warning(dial: Any) -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        registry.metadata.create_all(conn, tables=[registry.metadata.tables["dials"]])
        conn.exec_driver_sql('CREATE INDEX "uq_dials-x" ON dials (lower(code))')
    with engine.connect() as conn, pytest.warns(UserWarning, match="not a plain name"):
        found = _ops(conn)
    assert _schema_ops(found) == []


def test_mysql_puts_a_dropped_index_back_with_its_prefixes_and_order() -> None:
    from sqlalchemy.dialects import mysql

    from bast.models.migrate import _mysql_index_statements  # pyright: ignore[reportPrivateUsage]

    rows = [
        ("uq_dials_lower_code", 0, None, "lower(`code`)", None, "A"),
        ("uq_dials_lower_code", 0, "level", None, None, "D"),
        ("ix_dials_code", 1, "code", None, 10, "A"),
    ]
    assert _mysql_index_statements(rows, "dials", mysql.dialect().identifier_preparer) == {
        "uq_dials_lower_code": "CREATE UNIQUE INDEX uq_dials_lower_code ON dials ((lower(`code`)), level DESC)",
        "ix_dials_code": "CREATE INDEX ix_dials_code ON dials (code(10))",
    }
