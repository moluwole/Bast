"""`drop_tables_whole`: a revision that drops a table drops it with its indexes, never index by index.

Alembic writes a `drop_index` before each `drop_table` (the reverse of creating the table and then
its indexes). MySQL and MariaDB refuse to drop an index a foreign key needs (error 1553), so the
initial migration's downgrade failed there; dropping the table drops its indexes on every database.

`keep_sqlite_autoincrement` and `keep_sqlite_id_counter`: an Alembic batch rebuild on SQLite keeps a
table's AUTOINCREMENT and its id counter, finds the table it copies only when it can tell which one it
is, and warns when it cannot.
"""

import itertools
import textwrap
from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations, ops
from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, text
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


SHORT = "a" * 37  # `_alembic_tmp_` plus this is exactly Alembic's 50-character cut
LONG = SHORT + "b"


@pytest.mark.parametrize(("short_flag", "long_flag"), [("AUTOINCREMENT", ""), ("", "AUTOINCREMENT")])
def test_a_cut_temp_name_matching_two_tables_carries_nothing_and_warns(
    short_flag: str, long_flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two tables share the 37 characters left of the cut name: neither's setting is taken for the other.

    The warning goes to stderr (as `warn_before_ddl`'s does, so no logging setup can hide it) and names
    both tables it could be, not only the cut temp name."""
    with create_engine("sqlite://").begin() as conn:
        conn.execute(text(f"CREATE TABLE {SHORT} (id INTEGER NOT NULL PRIMARY KEY {short_flag}, a VARCHAR)"))
        conn.execute(text(f"CREATE TABLE {LONG} (id INTEGER NOT NULL PRIMARY KEY {long_flag}, a VARCHAR)"))
        sql = _rebuilt_sql(conn, LONG)
    assert "AUTOINCREMENT" not in sql.upper()
    warning = capsys.readouterr().err
    assert repr(SHORT) in warning
    assert repr(LONG) in warning
    assert "AUTOINCREMENT" in warning


def test_a_temp_table_without_an_original_warns(capsys: pytest.CaptureFixture[str]) -> None:
    with create_engine("sqlite://").begin() as conn:
        Table("_alembic_tmp_gone", MetaData(), Column("id", Integer, primary_key=True)).create(conn)
    warning = capsys.readouterr().err
    assert "'gone'" in warning
    assert "AUTOINCREMENT" in warning


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE TABLE x (id INTEGER PRIMARY KEY /* the key */ AUTOINCREMENT, a VARCHAR)",
        "CREATE TABLE x (id INTEGER, a VARCHAR, PRIMARY KEY (id AUTOINCREMENT))",
    ],
)
def test_an_autoincrement_spelling_not_recognised_warns(ddl: str, capsys: pytest.CaptureFixture[str]) -> None:
    """SQLite accepts these forms; Bast does not carry them over, but it says so instead of staying silent."""
    with create_engine("sqlite://").begin() as conn:
        conn.execute(text(ddl))
        _rebuilt_sql(conn, "x")
    warning = capsys.readouterr().err
    assert "'x'" in warning
    assert "AUTOINCREMENT" in warning


def test_a_plain_table_warns_about_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    with create_engine("sqlite://").begin() as conn:
        conn.execute(text("CREATE TABLE x (id INTEGER NOT NULL PRIMARY KEY, autoincrement_note VARCHAR)"))
        _rebuilt_sql(conn, "x")
    assert capsys.readouterr().err == ""


def test_a_text_key_that_mentions_autoincrement_still_rebuilds() -> None:
    """The keyword pattern inside a string default on a table that cannot be AUTOINCREMENT: no counter to copy."""
    with create_engine("sqlite://").begin() as conn:
        conn.execute(text("CREATE TABLE t (code TEXT PRIMARY KEY, note TEXT DEFAULT 'primary key autoincrement')"))
        conn.execute(text("INSERT INTO t (code) VALUES ('a')"))
        _rebuilt_sql(conn, "t")
        assert conn.execute(text("SELECT count(*) FROM t")).scalar_one() == 1


def test_a_column_named_autoincrement_does_not_add_it() -> None:
    with create_engine("sqlite://").begin() as conn:
        conn.execute(text("CREATE TABLE x (id INTEGER NOT NULL PRIMARY KEY, autoincrement_note VARCHAR)"))
        conn.execute(text("CREATE TABLE y (id INTEGER NOT NULL PRIMARY KEY, a VARCHAR DEFAULT 'autoincrement')"))
        assert "PRIMARY KEY AUTOINCREMENT" not in _rebuilt_sql(conn, "x").upper()
        assert "PRIMARY KEY AUTOINCREMENT" not in _rebuilt_sql(conn, "y").upper()


@pytest.mark.parametrize(
    "column",
    [
        "id INTEGER PRIMARY KEY AUTOINCREMENT",
        "id integer primary   key\n autoincrement",
        "id INTEGER PRIMARY KEY ON CONFLICT REPLACE AUTOINCREMENT",
        "id INTEGER PRIMARY KEY ASC ON CONFLICT ABORT AUTOINCREMENT",
    ],
)
def test_every_spelling_of_autoincrement_is_kept(column: str) -> None:
    with create_engine("sqlite://").begin() as conn:
        conn.execute(text(f"CREATE TABLE x ({column}, a VARCHAR)"))
        assert "AUTOINCREMENT" in _rebuilt_sql(conn, "x").upper()


def test_a_rebuild_in_an_attached_schema_keeps_autoincrement_and_the_counter() -> None:
    with create_engine("sqlite://").begin() as conn:
        conn.execute(text("ATTACH DATABASE ':memory:' AS aux"))
        conn.execute(text("CREATE TABLE aux.x (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, a VARCHAR)"))
        conn.execute(text("INSERT INTO aux.x (a) VALUES ('1'), ('2'), ('3')"))
        conn.execute(text("DELETE FROM aux.x WHERE id = 3"))
        with Operations.context(MigrationContext.configure(conn)) as operations:
            with operations.batch_alter_table("x", schema="aux", recreate="always") as batch:
                batch.add_column(Column("b", String))
        sql = conn.execute(text("SELECT sql FROM aux.sqlite_master WHERE name = 'x'")).scalar_one()
        assert "b VARCHAR" in sql
        assert "AUTOINCREMENT" in sql.upper()
        conn.execute(text("INSERT INTO aux.x (a) VALUES ('new')"))
        assert conn.execute(text("SELECT max(id) FROM aux.x")).scalar_one() == 4


def test_an_attached_schema_does_not_take_main_s_setting() -> None:
    with create_engine("sqlite://").begin() as conn:
        conn.execute(text("ATTACH DATABASE ':memory:' AS aux"))
        conn.execute(text("CREATE TABLE x (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, a VARCHAR)"))
        conn.execute(text("CREATE TABLE aux.x (id INTEGER NOT NULL PRIMARY KEY, a VARCHAR)"))
        with Operations.context(MigrationContext.configure(conn)) as operations:
            with operations.batch_alter_table("x", schema="aux", recreate="always") as batch:
                batch.add_column(Column("b", String))
        sql = conn.execute(text("SELECT sql FROM aux.sqlite_master WHERE name = 'x'")).scalar_one()
        assert "AUTOINCREMENT" not in sql.upper()


# `check_public_id_repeats`: a revision that moves a tenant model's public id to a key across the whole table first
# checks no id is held twice (ticket 17tnw2bu6zd).


_ORDER_NAMES = itertools.count()


@pytest.fixture
def orders(fresh_process: None) -> Iterator[None]:
    """A tenant model `Order` (table `orders`) whose public id is `uid`."""
    from bast import Model, field
    from bast.models import registry
    from tests.conftest import ALL_FEATURES

    class Meta:
        table = "orders"
        public_id = "uid"

    body = {
        "__module__": __name__,
        "__annotations__": {"uid": UUID, "code": str},
        "uid": field(unique=True, default=uuid4, read_only=True),
        "code": field(max_length=20, unique=True),
        "Meta": Meta,
    }
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        # A class name of its own each time: the ORM's string lookup table keeps every name it has mapped.
        Order: Any = type(f"Order{next(_ORDER_NAMES)}", (Model,), body)
        registry.configure(features=frozenset(ALL_FEATURES))
        try:
            assert Order.__table__.name == "orders"
            yield
        finally:
            registry.configure(features=frozenset(ALL_FEATURES))


def _tablewide_script() -> ops.MigrationScript:
    return ops.MigrationScript(
        "rev",
        ops.UpgradeOps(
            ops=[
                ops.ModifyTableOps(
                    "orders",
                    [
                        ops.DropConstraintOp("uq_orders_organization_id_uid", "orders", type_="unique"),
                        ops.CreateUniqueConstraintOp("uq_orders_uid", "orders", ["uid"]),
                    ],
                )
            ]
        ),
        ops.DowngradeOps(
            ops=[
                ops.ModifyTableOps(
                    "orders",
                    [
                        ops.DropConstraintOp("uq_orders_uid", "orders", type_="unique"),
                        ops.CreateUniqueConstraintOp("uq_orders_organization_id_uid", "orders", ["organization_id", "uid"]),
                    ],
                )
            ]
        ),
    )


def _shape(operations: list[Any]) -> list[Any]:
    return [
        (type(op).__name__, getattr(op, "table", None) or getattr(op, "table_name", None), [_op_name(inner) for inner in getattr(op, "ops", [])])
        for op in operations
    ]


def _op_name(op: Any) -> str | None:
    return getattr(op, "constraint_name", None) or getattr(op, "index_name", None)


def test_a_tablewide_public_id_key_is_checked_before_it_is_added(orders: None) -> None:
    from bast.models.migrate import PublicIdRepeatsCheckOp, check_public_id_repeats

    script = _tablewide_script()
    downgrade = _shape(script.downgrade_ops_list[0].ops)
    check_public_id_repeats(script)
    upgrade = script.upgrade_ops_list[0].ops
    assert _shape(upgrade) == [
        ("PublicIdRepeatsCheckOp", "orders", []),
        ("ModifyTableOps", "orders", ["uq_orders_uid", "uq_orders_organization_id_uid"]),
    ]
    assert isinstance(upgrade[0], PublicIdRepeatsCheckOp) and upgrade[0].column == "uid"
    assert _shape(script.downgrade_ops_list[0].ops) == downgrade


def test_drop_tables_whole_runs_the_check(orders: None) -> None:
    """Every project's env.py calls `drop_tables_whole`: the step reaches existing projects through it."""
    script = _tablewide_script()
    drop_tables_whole(script)
    assert _shape(script.upgrade_ops_list[0].ops)[0] == ("PublicIdRepeatsCheckOp", "orders", [])


def test_a_unique_index_on_the_public_id_is_checked_too(orders: None) -> None:
    from bast.models.migrate import check_public_id_repeats

    script = ops.MigrationScript(
        "rev",
        ops.UpgradeOps(
            ops=[
                ops.ModifyTableOps(
                    "orders",
                    [
                        ops.DropIndexOp("uq_orders_organization_id_uid", "orders"),
                        ops.CreateIndexOp("uq_orders_uid", "orders", ["uid"], unique=True),
                    ],
                )
            ]
        ),
        ops.DowngradeOps(ops=[]),
    )
    check_public_id_repeats(script)
    assert _shape(script.upgrade_ops_list[0].ops) == [
        ("PublicIdRepeatsCheckOp", "orders", []),
        ("ModifyTableOps", "orders", ["uq_orders_uid", "uq_orders_organization_id_uid"]),
    ]


def test_other_unique_keys_and_new_tables_are_left_alone(orders: None) -> None:
    from bast.models.migrate import check_public_id_repeats

    script = ops.MigrationScript(
        "rev",
        ops.UpgradeOps(
            ops=[
                ops.ModifyTableOps(
                    "orders",
                    [
                        ops.DropConstraintOp("uq_orders_organization_id_code", "orders", type_="unique"),
                        ops.CreateUniqueConstraintOp("uq_orders_code", "orders", ["code"]),
                        ops.CreateIndexOp("ix_orders_uid", "orders", ["uid"]),  # not unique
                        ops.CreateUniqueConstraintOp("uq_orders_uid_code", "orders", ["uid", "code"]),
                    ],
                ),
                ops.ModifyTableOps(  # a table no model has
                    "elsewhere", [ops.CreateUniqueConstraintOp("uq_elsewhere_uid", "elsewhere", ["uid"])]
                ),
                ops.CreateTableOp("orders_new", [Column("uid", String(36), unique=True)]),
            ]
        ),
        ops.DowngradeOps(ops=[]),
    )
    before = _shape(script.upgrade_ops_list[0].ops)
    check_public_id_repeats(script)
    assert _shape(script.upgrade_ops_list[0].ops) == before


def _rendered_check() -> str:
    from alembic.autogenerate import render_python_code

    from bast.models.migrate import PublicIdRepeatsCheckOp

    return render_python_code(ops.UpgradeOps(ops=[PublicIdRepeatsCheckOp("orders", "uid")]))


def test_the_check_renders_plain_alembic_code() -> None:
    code = _rendered_check()
    assert "bast" not in code.replace("bast_", "")  # no `bast` import: a revision imports nothing from Bast
    for part in ("GROUP BY", "HAVING COUNT(*) > 1", "raise RuntimeError(", "'orders'", "'uid'", "UPGRADE.md"):
        assert part in code, (part, code)
    assert "op.get_bind().dialect.identifier_preparer" in code


def _run_check(conn: Connection) -> None:
    from alembic import op

    # `render_python_code` indents the body as in `upgrade()`, between its two marker comments.
    code = textwrap.dedent("\n".join(line for line in _rendered_check().splitlines() if not line.startswith("# ###")))
    with Operations.context(MigrationContext.configure(conn)):
        exec(compile(code, "<revision>", "exec"), {"op": op, "sa": __import__("sqlalchemy")})  # noqa: S102


def test_the_rendered_check_passes_unique_ids_and_stops_repeated_ones_without_the_value() -> None:
    with create_engine("sqlite://").begin() as conn:
        conn.execute(text("CREATE TABLE orders (id INTEGER PRIMARY KEY, organization_id INTEGER, uid VARCHAR)"))
        conn.execute(text("INSERT INTO orders (organization_id, uid) VALUES (1, 'secret-a'), (2, 'secret-b')"))
        _run_check(conn)
        conn.execute(text("INSERT INTO orders (organization_id, uid) VALUES (2, 'secret-a'), (3, 'secret-a')"))
        conn.execute(text("INSERT INTO orders (organization_id, uid) VALUES (1, 'secret-c'), (3, 'secret-c')"))
        with pytest.raises(RuntimeError) as raised:
            _run_check(conn)
    message = str(raised.value)
    assert message.startswith("orders: 2 public id(s) in column uid are held by more than one row"), message
    assert "Public ids unique across the whole table" in message and "UPGRADE.md" in message
    assert "secret" not in message
