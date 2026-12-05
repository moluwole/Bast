"""`drop_tables_whole`: a revision that drops a table drops it with its indexes, never index by index.

Alembic writes a `drop_index` before each `drop_table` (the reverse of creating the table and then
its indexes). MySQL and MariaDB refuse to drop an index a foreign key needs (error 1553), so the
initial migration's downgrade failed there; dropping the table drops its indexes on every database.
"""

from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations, ops
from sqlalchemy import Column, String, create_engine, text
from sqlalchemy.engine import Connection

from bast.models.migrate import drop_tables_whole


def _script(*downgrade: ops.MigrateOperation) -> ops.MigrationScript:
    return ops.MigrationScript("rev", ops.UpgradeOps(ops=[]), ops.DowngradeOps(ops=list(downgrade)))


def test_index_drops_of_a_dropped_table_are_removed() -> None:
    script = _script(
        ops.ModifyTableOps("orders", [ops.DropIndexOp("ix_orders_customer_id", "orders")]),
        ops.DropTableOp("orders"),
    )
    drop_tables_whole(script)
    [only] = script.downgrade_ops_list[0].ops
    assert isinstance(only, ops.DropTableOp)
    assert only.table_name == "orders"


def test_index_drops_of_a_kept_table_stay() -> None:
    script = _script(
        ops.ModifyTableOps(
            "orders",
            [ops.DropIndexOp("ix_orders_customer_id", "orders"), ops.DropColumnOp("orders", "note")],
        ),
        ops.ModifyTableOps("customers", [ops.DropIndexOp("ix_customers_name", "customers")]),
        ops.DropTableOp("countries"),
    )
    drop_tables_whole(script)
    kinds = [
        (type(op).__name__, [type(inner).__name__ for inner in getattr(op, "ops", [])])
        for op in script.downgrade_ops_list[0].ops
    ]
    assert kinds == [
        ("ModifyTableOps", ["DropIndexOp", "DropColumnOp"]),
        ("ModifyTableOps", ["DropIndexOp"]),
        ("DropTableOp", []),
    ]


def test_upgrade_ops_are_cleaned_too() -> None:
    """A revision made with --allow-drop-tables drops tables in its upgrade."""
    script = ops.MigrationScript(
        "rev",
        ops.UpgradeOps(
            ops=[ops.ModifyTableOps("legacy", [ops.DropIndexOp("ix_legacy_a", "legacy")]), ops.DropTableOp("legacy")]
        ),
        ops.DowngradeOps(ops=[]),
    )
    drop_tables_whole(script)
    assert [type(op).__name__ for op in script.upgrade_ops_list[0].ops] == ["DropTableOp"]


def _rebuilt_sql(conn: Connection, name: str) -> str:
    """Create `name` with a `CREATE TABLE`, rebuild it with an Alembic batch operation, return its SQL."""
    with Operations.context(MigrationContext.configure(conn)) as operations:
        with operations.batch_alter_table(name, recreate="always") as batch:
            batch.add_column(Column("b", String))
    sql = conn.execute(text("SELECT sql FROM sqlite_master WHERE name = :n"), {"n": name}).scalar_one()
    assert isinstance(sql, str)
    return sql


def test_a_batch_rebuild_keeps_autoincrement() -> None:
    with create_engine("sqlite://").begin() as conn:
        conn.execute(text("CREATE TABLE x (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, a VARCHAR)"))
        assert "AUTOINCREMENT" in _rebuilt_sql(conn, "x").upper()
        conn.execute(text("INSERT INTO x (a) VALUES ('one'), ('two')"))
        conn.execute(text("DELETE FROM x WHERE id = 2"))
        conn.execute(text("INSERT INTO x (a) VALUES ('three')"))
        assert conn.execute(text("SELECT max(id) FROM x")).scalar_one() == 3


def test_a_batch_rebuild_adds_no_autoincrement_to_a_table_without_it() -> None:
    with create_engine("sqlite://").begin() as conn:
        conn.execute(text("CREATE TABLE x (id INTEGER NOT NULL PRIMARY KEY, a VARCHAR)"))
        assert "AUTOINCREMENT" not in _rebuilt_sql(conn, "x").upper()


def test_a_batch_rebuild_of_a_long_table_name_keeps_autoincrement() -> None:
    """Alembic cuts the temp table's name to 50 characters; the original is still found."""
    name = "t" * 60
    with create_engine("sqlite://").begin() as conn:
        conn.execute(text(f"CREATE TABLE {name} (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, a VARCHAR)"))
        assert "AUTOINCREMENT" in _rebuilt_sql(conn, name).upper()


@pytest.mark.parametrize("name", ["x", "t" * 60])
def test_an_unrelated_table_is_left_alone(name: str) -> None:
    with create_engine("sqlite://").begin() as conn:
        conn.execute(text("CREATE TABLE other (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT)"))
        conn.execute(text(f"CREATE TABLE {name} (id INTEGER NOT NULL PRIMARY KEY, a VARCHAR)"))
        assert "AUTOINCREMENT" not in _rebuilt_sql(conn, name).upper()


def _rebuild_alter(operations: Operations, name: str) -> None:
    """A change Alembic can only make on SQLite by rebuilding the table (`recreate="auto"`)."""
    with operations.batch_alter_table(name) as batch:
        batch.alter_column("a", existing_type=String(), nullable=False)


def _rebuild_always(operations: Operations, name: str) -> None:
    with operations.batch_alter_table(name, recreate="always") as batch:
        batch.add_column(Column("b", String))


@pytest.mark.parametrize("rebuild", [_rebuild_always, _rebuild_alter])
def test_a_batch_rebuild_keeps_the_id_counter(rebuild: Any) -> None:
    """Ids freed at the top of the table before a rebuild are not handed out again after it."""
    with create_engine("sqlite://").begin() as conn:
        original = "CREATE TABLE x (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, a VARCHAR)"
        conn.execute(text(original))
        conn.execute(text("INSERT INTO x (a) VALUES ('1'), ('2'), ('3'), ('4'), ('5')"))
        conn.execute(text("DELETE FROM x WHERE id >= 4"))
        with Operations.context(MigrationContext.configure(conn)) as operations:
            rebuild(operations, "x")
        sql = conn.execute(text("SELECT sql FROM sqlite_master WHERE name = 'x'")).scalar_one()
        assert sql != original  # the table was rebuilt
        assert "AUTOINCREMENT" in sql.upper()
        sequence = conn.execute(text("SELECT name, seq FROM sqlite_sequence")).all()
        assert [tuple(row) for row in sequence] == [("x", 5)]
        conn.execute(text("INSERT INTO x (a) VALUES ('new')"))
        assert conn.execute(text("SELECT max(id) FROM x")).scalar_one() == 6
