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
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.util import CommandError
from alembic.operations import Operations, ops
from sqlalchemy import Column, Integer, MetaData, String, Table, UniqueConstraint, create_engine, text
from sqlalchemy.engine import Connection

from bast import Model, field
from bast.models import registry
from bast.models.migrate import drop_tables_whole
from tests.conftest import ALL_FEATURES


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


def _column_drops() -> tuple[ops.DropColumnOp, ops.DropColumnOp]:
    """A drop of a column with a database default (with an `if_exists` and a keyword of its own), and one without."""
    with_default = ops.DropColumnOp.from_column_and_tablename(
        None, "orders", Column("is_archived", Integer, nullable=False, server_default="0")
    )
    with_default.if_exists = True
    with_default.kw["mysql_extra"] = "x"
    plain = ops.DropColumnOp.from_column_and_tablename(None, "orders", Column("note", String(10)))
    return with_default, plain


def test_a_dropped_column_with_a_default_is_dropped_with_it_and_stays_a_drop_column_op() -> None:
    """SQL Server refuses to drop a column its default constraint is on (error 5074): the drop carries
    `mssql_drop_default=True`. The op stays a `DropColumnOp`: every project's env.py lists a revision's drops by
    that exact class name, for `panther migration:create`'s data-loss warning."""
    with_default, plain = _column_drops()
    script = _script()
    script.upgrade_ops_list[0].ops = [ops.ModifyTableOps("orders", [with_default, plain])]
    drop_tables_whole(script)
    [table] = script.upgrade_ops_list[0].ops
    assert isinstance(table, ops.ModifyTableOps)
    first, second = table.ops
    assert type(first).__name__ == "DropColumnOp" and type(second).__name__ == "DropColumnOp"
    assert isinstance(first, ops.DropColumnOp) and isinstance(second, ops.DropColumnOp)
    assert first.kw == {"mysql_extra": "x", "mssql_drop_default": True}
    assert first.if_exists is True
    assert second.kw == {}


def _unique(table: str, name: str, **options: Any) -> UniqueConstraint:
    """A unique constraint on a table of its own, as Alembic makes one from what the database reflects."""
    constraint = UniqueConstraint("a", name=name, **options)
    Table(table, MetaData(), Column("id", Integer, primary_key=True), Column("a", Integer), constraint)
    return constraint


def _rendered_uniques(**options: Any) -> list[str]:
    """The lines that make a unique constraint with these options, in a revision that `drop_tables_whole` has seen:
    added to a table, added in a `ModifyTableOps`, and in a `create_table`, each in the upgrade and the downgrade."""
    from alembic.autogenerate import render_python_code

    def operations() -> list[ops.MigrateOperation]:
        nested = ops.CreateUniqueConstraintOp.from_constraint(_unique("parts", "uq_nested", **options))
        created = _unique("bolts", "uq_created", **options).table
        return [
            ops.CreateUniqueConstraintOp.from_constraint(_unique("screws", "uq_alone", **options)),
            ops.ModifyTableOps("parts", [nested]),
            ops.CreateTableOp.from_table(created),
        ]

    script = _script(*operations())
    script.upgrade_ops_list[0].ops = operations()
    drop_tables_whole(script)
    code = [render_python_code(container) for container in (script.upgrade_ops_list[0], script.downgrade_ops_list[0])]
    lines = [line.strip() for text_ in code for line in text_.splitlines() if "uq_" in line]
    assert len(lines) == 6, code
    return lines


def test_a_plain_unique_constraint_says_nothing_about_nulls() -> None:
    """False is what every plain unique constraint reflects as on PostgreSQL. It would render as `NULLS DISTINCT`,
    which PostgreSQL 12 to 14 cannot parse (ticket 17tnw2buh7k). The other options stay."""
    lines = _rendered_uniques(postgresql_nulls_not_distinct=False, postgresql_include=["id"], deferrable=True)
    for line in lines:
        assert "nulls_not_distinct" not in line, line
        assert "postgresql_include=['id']" in line and "deferrable=True" in line, line


def test_a_nulls_not_distinct_constraint_stays_one() -> None:
    for line in _rendered_uniques(postgresql_nulls_not_distinct=True):
        assert "postgresql_nulls_not_distinct=True" in line, line


def test_a_unique_constraint_with_no_option_gets_none() -> None:
    for line in _rendered_uniques():
        assert "postgresql_" not in line, line


def _rendered_drops(*, batch: bool) -> str:
    from alembic.autogenerate import render_python_code

    with_default, plain = _column_drops()
    with_default.kw.pop("mysql_extra")
    with_default.if_exists = None
    script = _script()
    script.upgrade_ops_list[0].ops = [ops.ModifyTableOps("orders", [with_default, plain])]
    drop_tables_whole(script)
    return render_python_code(script.upgrade_ops_list[0], render_as_batch=batch)


def test_the_drop_renders_the_flag() -> None:
    code = _rendered_drops(batch=False)
    assert "op.drop_column('orders', 'is_archived', mssql_drop_default=True)" in code, code
    assert "op.drop_column('orders', 'note')" in code, code


def test_the_batch_drop_renders_the_flag() -> None:
    code = _rendered_drops(batch=True)
    assert "batch_op.drop_column('is_archived', mssql_drop_default=True)" in code, code
    assert "batch_op.drop_column('note')" in code, code


def test_the_drop_renders_only_the_flag_bast_sets() -> None:
    """Another keyword on the op (one Alembic leaves out, whose value may not even be a literal) is not
    written into the revision: only `mssql_drop_default`, which Bast sets, is."""
    from alembic.autogenerate import render_python_code

    with_default, plain = _column_drops()
    with_default.if_exists = None
    with_default.kw["mssql_other"] = object()
    plain.kw["mysql_extra"] = "y"
    script = _script()
    script.upgrade_ops_list[0].ops = [ops.ModifyTableOps("orders", [with_default, plain])]
    drop_tables_whole(script)
    code = render_python_code(script.upgrade_ops_list[0])
    assert "op.drop_column('orders', 'is_archived', mssql_drop_default=True)" in code, code
    assert "op.drop_column('orders', 'note')" in code, code
    assert "mysql_extra" not in code and "mssql_other" not in code, code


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
                        ops.CreateUniqueConstraintOp(
                            "uq_orders_organization_id_uid", "orders", ["organization_id", "uid"]
                        ),
                    ],
                )
            ]
        ),
    )


def _shape(operations: list[Any]) -> list[Any]:
    return [
        (
            type(op).__name__,
            getattr(op, "table", None) or getattr(op, "table_name", None),
            [_op_name(inner) for inner in getattr(op, "ops", [])],
        )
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
        ("PublicIdRepeatsStopOp", None, []),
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
        ("PublicIdRepeatsStopOp", None, []),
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


def _rendered_checks(*tables: str) -> str:
    """The checks `check_public_id_repeats` writes for `tables` (public id `uid` each), rendered."""
    from alembic.autogenerate import render_python_code

    from bast.models.migrate import public_id_repeats_checks

    return render_python_code(ops.UpgradeOps(ops=public_id_repeats_checks([(table, "uid") for table in tables])))


def _rendered_check() -> str:
    return _rendered_checks("orders")


def test_the_check_renders_plain_alembic_code() -> None:
    code = _rendered_check()
    assert "bast" not in code.replace("bast_", "")  # no `bast` import: a revision imports nothing from Bast
    for part in ("GROUP BY", "HAVING COUNT(*) > 1", "raise CommandError(", "'orders'", "'uid'", "UPGRADE.md"):
        assert part in code, (part, code)
    assert "op.get_bind().dialect.identifier_preparer" in code


def _run_code(code: str, bind: Any) -> None:
    from alembic import op

    # `render_python_code` indents the body as in `upgrade()`, between its two marker comments.
    code = textwrap.dedent("\n".join(line for line in code.splitlines() if not line.startswith("# ###")))
    with Operations.context(MigrationContext.configure(bind)):
        exec(compile(code, "<revision>", "exec"), {"op": op, "CommandError": CommandError})  # noqa: S102


def _run_check(conn: Connection) -> None:
    _run_code(_rendered_check(), conn)


def test_the_rendered_check_passes_unique_ids_and_stops_repeated_ones_without_the_value() -> None:
    with create_engine("sqlite://").begin() as conn:
        conn.execute(text("CREATE TABLE orders (id INTEGER PRIMARY KEY, organization_id INTEGER, uid VARCHAR)"))
        conn.execute(text("INSERT INTO orders (organization_id, uid) VALUES (1, 'secret-a'), (2, 'secret-b')"))
        _run_check(conn)
        conn.execute(text("INSERT INTO orders (organization_id, uid) VALUES (2, 'secret-a'), (3, 'secret-a')"))
        conn.execute(text("INSERT INTO orders (organization_id, uid) VALUES (1, 'secret-c'), (3, 'secret-c')"))
        with pytest.raises(CommandError) as raised:
            _run_check(conn)
    lines = str(raised.value).splitlines()
    assert lines[0] == "orders: 2 public id(s) in column uid are held by more than one row", lines
    assert len(lines) == 2 and "Public ids unique across the whole table" in lines[1] and "UPGRADE.md" in lines[1]
    assert "secret" not in str(raised.value)


def test_every_table_with_repeats_is_named_in_one_error() -> None:
    """Every check counts its table; one step after them all stops the upgrade, one line per table, so a second
    table's repeats are not found only on the next run."""
    with create_engine("sqlite://").begin() as conn:
        for table in ("orders", "invoices", "notes"):
            conn.execute(text(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, uid VARCHAR)"))
        conn.execute(text("INSERT INTO orders (uid) VALUES ('secret-a'), ('secret-a')"))
        conn.execute(text("INSERT INTO invoices (uid) VALUES ('secret-b'), ('secret-b'), ('secret-c'), ('secret-c')"))
        conn.execute(text("INSERT INTO notes (uid) VALUES ('secret-d'), ('secret-e')"))
        with pytest.raises(CommandError) as raised:
            _run_code(_rendered_checks("orders", "notes", "invoices"), conn)
    message = str(raised.value)
    assert message.splitlines()[:2] == [
        "orders: 1 public id(s) in column uid are held by more than one row",
        "invoices: 2 public id(s) in column uid are held by more than one row",
    ], message
    assert "notes" not in message and "secret" not in message
    assert len(message.splitlines()) == 3 and "UPGRADE.md" in message.splitlines()[2]


class _PercentBind:
    """What the rendered check reads of `op.get_bind()`, on a driver whose paramstyle formats with `%`: the SQL it
    is handed, after the `%` formatting such a driver applies even with no parameters (asyncmy, aiomysql)."""

    def __init__(self, paramstyle: str) -> None:
        from sqlalchemy.dialects import mysql

        self.dialect = mysql.dialect(paramstyle=paramstyle)
        self.executed: list[str] = []

    def exec_driver_sql(self, sql: str) -> "_PercentBind":
        self.executed.append(sql % () if self.dialect.paramstyle in ("format", "pyformat") else sql)
        return self

    def scalar(self) -> int:
        return 0


@pytest.mark.parametrize("paramstyle", ["format", "pyformat", "qmark"])
def test_a_percent_sign_in_a_name_reaches_the_database_as_written(paramstyle: str) -> None:
    from alembic.autogenerate import render_python_code

    from bast.models.migrate import public_id_repeats_checks

    code = render_python_code(ops.UpgradeOps(ops=public_id_repeats_checks([("odd%stable", "u%id")])))
    bind = _PercentBind(paramstyle)
    body = textwrap.dedent("\n".join(line for line in code.splitlines() if not line.startswith("# ###")))
    stub_op = type("Op", (), {"get_bind": staticmethod(lambda: bind)})
    exec(compile(body, "<revision>", "exec"), {"op": stub_op, "CommandError": CommandError})  # noqa: S102
    [sql] = bind.executed
    assert "`odd%stable`" in sql and "`u%id`" in sql and "%%" not in sql, sql


def test_a_percent_sign_in_a_name_is_checked_on_the_test_database() -> None:
    """On the test database's own driver (`TEST_DATABASE_URL`, or SQLite): a table whose name holds a `%`."""
    import asyncio
    import os

    from sqlalchemy import pool
    from sqlalchemy.ext.asyncio import create_async_engine

    url = os.environ.get("TEST_DATABASE_URL") or "sqlite+aiosqlite://"
    table = Table("bast_odd%table", MetaData(), Column("id", Integer, primary_key=True), Column("uid", String(40)))

    def work(conn: Connection) -> str:
        table.drop(conn, checkfirst=True)
        table.create(conn)
        try:
            conn.execute(table.insert(), [{"uid": "secret-a"}, {"uid": "secret-a"}])
            with pytest.raises(CommandError) as raised:
                _run_code(_rendered_checks("bast_odd%table"), conn)
            return str(raised.value)
        finally:
            table.drop(conn)

    async def go() -> str:
        engine = create_async_engine(url, poolclass=pool.NullPool)
        try:
            async with engine.begin() as conn:
                return await conn.run_sync(work)
        finally:
            await engine.dispose()

    message = asyncio.run(go())
    assert message.startswith("bast_odd%table: 1 public id(s) in column uid are held"), message


class _RenderContext:
    """What the renderer reads of Alembic's `AutogenContext`: the revision's imports."""

    def __init__(self) -> None:
        self.imports: set[str] = set()


def test_the_rendered_check_imports_command_error_from_alembic() -> None:
    """A refused upgrade is a `CommandError`, which `panther migration:run` shows as one line, not a traceback."""
    from bast.models.migrate import PublicIdRepeatsStopOp
    from bast.models.migrate import _render_public_id_repeats_stop  # pyright: ignore[reportPrivateUsage]

    context = _RenderContext()
    _render_public_id_repeats_stop(context, PublicIdRepeatsStopOp())
    assert context.imports == {"from alembic.util import CommandError"}


def test_braces_in_a_name_are_not_read_as_the_message_s_fields() -> None:
    from bast.models.migrate import PublicIdRepeatsCheckOp
    from bast.models.migrate import _render_public_id_repeats_check  # pyright: ignore[reportPrivateUsage]

    lines = _render_public_id_repeats_check(_RenderContext(), PublicIdRepeatsCheckOp("odd{t}", "c{x}"))
    [added] = [line for line in lines if line.startswith("bast_repeats.append(")]
    message = eval(added.removeprefix("bast_repeats.append(").removesuffix(")"), {"bast_repeated": 3})  # noqa: S307
    assert message == "odd{t}: 3 public id(s) in column c{x} are held by more than one row", message


def _two_table_script() -> ops.MigrationScript:
    def moved(table: str) -> ops.ModifyTableOps:
        return ops.ModifyTableOps(
            table,
            [
                ops.DropConstraintOp(f"uq_{table}_organization_id_uid", table, type_="unique"),
                ops.CreateUniqueConstraintOp(f"uq_{table}_uid", table, ["uid"]),
            ],
        )

    return ops.MigrationScript(
        "rev",
        ops.UpgradeOps(
            ops=[
                ops.ModifyTableOps("orders", [ops.AddColumnOp("orders", Column("note", String(20)))]),
                moved("orders"),
                ops.CreateTableOp("countries", [Column("id", Integer, primary_key=True)]),
                moved("invoices"),
            ]
        ),
        ops.DowngradeOps(ops=[]),
    )


def test_every_check_runs_before_any_change(orders: None) -> None:
    """On MySQL and MariaDB each DDL statement commits: a repeat found in the second table must stop the revision
    before the first table's key has moved, or a re-run finds that key there already."""
    from bast.models.migrate import check_public_id_repeats

    class Meta:
        table = "invoices"
        public_id = "uid"

    body = {
        "__module__": __name__,
        "__annotations__": {"uid": UUID},
        "uid": field(unique=True, default=uuid4, read_only=True),
        "Meta": Meta,
    }
    type(f"Invoice{next(_ORDER_NAMES)}", (Model,), body)
    registry.configure(features=frozenset(ALL_FEATURES))
    script = _two_table_script()
    check_public_id_repeats(script)
    assert _shape(script.upgrade_ops_list[0].ops) == [
        ("PublicIdRepeatsCheckOp", "orders", []),
        ("PublicIdRepeatsCheckOp", "invoices", []),
        ("PublicIdRepeatsStopOp", None, []),
        ("ModifyTableOps", "orders", [None]),
        ("ModifyTableOps", "orders", ["uq_orders_uid", "uq_orders_organization_id_uid"]),
        ("CreateTableOp", "countries", []),
        ("ModifyTableOps", "invoices", ["uq_invoices_uid", "uq_invoices_organization_id_uid"]),
    ]


# `compare_sqlserver_public_id_keys`: SQL Server reflects no unique constraints, so Bast compares the public id key.


class _Inspector:
    def __init__(self, tables: set[str], columns: list[str]) -> None:
        self.tables = tables
        self.columns = columns

    def get_table_names(self) -> list[str]:
        return sorted(self.tables)

    def get_columns(self, table: str) -> list[dict[str, Any]]:
        return [{"name": name} for name in self.columns]


class _Dialect:
    def __init__(self, name: str) -> None:
        self.name = name


class _Connection:
    def __init__(self, dialect: str) -> None:
        self.dialect = _Dialect(dialect)


class _AutogenContext:
    def __init__(self, dialect: str, *, allowed: bool = True) -> None:
        self.connection = _Connection(dialect)
        self.metadata = registry.metadata
        self.sorted_tables = [registry.metadata.tables["orders"]]
        self.allowed = allowed

    def run_object_filters(self, *_: Any) -> bool:
        return self.allowed


def _compare(
    monkeypatch: pytest.MonkeyPatch,
    keys: dict[str, tuple[tuple[str, ...], bool]],
    *,
    dialect: str = "mssql",
    tables: frozenset[str] = frozenset({"orders"}),
    columns: tuple[str, ...] = ("id", "organization_id", "uid", "code"),
    allowed: bool = True,
) -> list[Any]:
    from bast.models import migrate

    monkeypatch.setattr(migrate, "sa_inspect", lambda _: _Inspector(set(tables), list(columns)))
    monkeypatch.setattr(migrate, "_sqlserver_unique_keys", lambda _, table: keys)
    upgrade = ops.UpgradeOps(ops=[])
    migrate.compare_sqlserver_public_id_keys(_AutogenContext(dialect, allowed=allowed), upgrade, None)
    return upgrade.ops


_OLD_CONSTRAINT = {"uq_orders_organization_id_uid": (("organization_id", "uid"), True)}


def test_sql_server_gets_the_tablewide_key_and_loses_the_old_one(orders: None, monkeypatch: pytest.MonkeyPatch) -> None:
    [change] = _compare(monkeypatch, _OLD_CONSTRAINT)
    assert _shape([change]) == [("ModifyTableOps", "orders", ["uq_orders_uid", "uq_orders_organization_id_uid"])]
    add, drop = change.ops
    assert isinstance(add, ops.CreateUniqueConstraintOp) and add.columns == ["uid"]
    assert isinstance(drop, ops.DropConstraintOp) and drop.constraint_type == "unique"
    [back] = ops.UpgradeOps(ops=[change]).reverse().ops  # the downgrade can create the old key again
    assert _shape([back]) == [("ModifyTableOps", "orders", ["uq_orders_organization_id_uid", "uq_orders_uid"])]
    recreated = back.ops[0]
    assert isinstance(recreated, ops.CreateUniqueConstraintOp) and recreated.columns == ["organization_id", "uid"]


def test_an_old_key_sql_server_has_as_an_index_is_dropped_as_one(orders: None, monkeypatch: pytest.MonkeyPatch) -> None:
    [change] = _compare(monkeypatch, {"uq_orders_organization_id_uid": (("organization_id", "uid"), False)})
    drop = change.ops[1]
    assert isinstance(drop, ops.DropIndexOp) and drop.index_name == "uq_orders_organization_id_uid"


@pytest.mark.parametrize(
    "keys",
    [
        {},  # no old key
        {"uq_orders_organization_id_uid": (("uid", "organization_id"), True)},  # not its columns
        {"uq_orders_organization_id_uid": (("organization_id", "uid", "code"), True)},
    ],
)
def test_only_the_old_key_over_exactly_its_columns_is_dropped(
    orders: None, monkeypatch: pytest.MonkeyPatch, keys: dict[str, tuple[tuple[str, ...], bool]]
) -> None:
    [change] = _compare(monkeypatch, keys)
    assert _shape([change]) == [("ModifyTableOps", "orders", ["uq_orders_uid"])]


@pytest.mark.parametrize(
    "case",
    [
        {"dialect": "postgresql"},
        {"dialect": "mysql"},
        {"dialect": "sqlite"},
        {"keys": {"uq_orders_uid": (("uid",), True), **_OLD_CONSTRAINT}},  # the key is there already
        {"tables": frozenset()},  # a table this revision creates
        {"columns": ("id", "organization_id", "code")},  # the column is new: Alembic adds it with its key
        {"allowed": False},  # the app's include_object leaves the table alone
    ],
)
def test_sql_server_comparison_leaves_the_rest_alone(
    orders: None, monkeypatch: pytest.MonkeyPatch, case: dict[str, Any]
) -> None:
    keys = case.pop("keys", _OLD_CONSTRAINT)
    assert _compare(monkeypatch, keys, **case) == []


def test_the_organizations_check_names_a_table_with_its_schema(tmp_path: Path) -> None:
    """A tenant table in a schema is named `schema.table` in the refusal, so the right one is found."""
    import sqlalchemy as sa
    from alembic.autogenerate import render_python_code

    from bast.models.migrate import OrganizationsEmptyCheckOp

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'main.db'}")
    with engine.begin() as conn:
        conn.exec_driver_sql(f"ATTACH DATABASE '{tmp_path / 'tenant.db'}' AS tenant")
        conn.exec_driver_sql("CREATE TABLE tenant.customers (id INTEGER)")
        conn.exec_driver_sql("INSERT INTO tenant.customers VALUES (1)")
        code = render_python_code(ops.UpgradeOps([OrganizationsEmptyCheckOp((("customers", "tenant"),))]))
        operations = Operations(MigrationContext.configure(conn))
        with pytest.raises(CommandError, match=r"^Tables with rows: tenant\.customers\. "):
            namespace: dict[str, Any] = {"op": operations, "sa": sa, "CommandError": CommandError}
            exec("def upgrade():\n    " + code + "\n", namespace)
            namespace["upgrade"]()
