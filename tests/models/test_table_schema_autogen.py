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
