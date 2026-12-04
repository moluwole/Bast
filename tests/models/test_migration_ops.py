"""`drop_tables_whole`: a revision that drops a table drops it with its indexes, never index by index.

Alembic writes a `drop_index` before each `drop_table` (the reverse of creating the table and then
its indexes). MySQL and MariaDB refuse to drop an index a foreign key needs (error 1553), so the
initial migration's downgrade failed there; dropping the table drops its indexes on every database.
"""

from alembic.operations import ops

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
