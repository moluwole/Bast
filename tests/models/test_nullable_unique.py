"""A nullable unique field holds any number of NULLs on every database (Cody I-4).

SQL Server's unique constraint treats NULL as one value: a second row without a value was refused
there and nowhere else. A nullable unique column (and a tenant model's `(organization_id, column)` key,
and a unique key with a nullable column) is a unique index filtered `WHERE <column> IS NOT NULL` on SQL
Server and a plain unique index elsewhere, the same in `create_all` and in a migration.
"""

from collections.abc import AsyncIterator
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata, render_python_code
from alembic.migration import MigrationContext
from alembic.operations import ops
from sqlalchemy.dialects import mssql, mysql, postgresql, sqlite
from sqlalchemy.schema import CreateIndex

from bast import Model, field
from bast._context import context, system
from bast.database import Database
from bast.errors import InvalidInput
from bast.models import registry
from bast.models.migrate import compare_type, render_item
from bast.organizations import Organization
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

ALL = frozenset(ALL_FEATURES)
SYSTEM = system("t")
TABLES = ("gadgets", "tenant_gadgets")


@pytest.fixture
def models() -> Any:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Gadget(Model):
            name: str = field(max_length=50)
            serial: str | None = field(unique=True, max_length=40, default=None)

            class Meta:
                global_model = True

        class TenantGadget(Model):
            serial: str | None = field(unique=True, max_length=40, default=None)

        registry.configure(features=ALL)
        yield Gadget, TenantGadget


@pytest.fixture
async def tables(database: Database, models: Any) -> AsyncIterator[Any]:
    created = [registry.metadata.tables[name] for name in TABLES]
    async with database.engine.begin() as conn:
        for table in created:
            await conn.run_sync(table.create)
    try:
        yield models
    finally:
        async with database.engine.begin() as conn:
            for table in reversed(created):
                await conn.run_sync(table.drop)


async def test_two_nulls_and_a_duplicate_value(database: Database, tables: Any) -> None:
    gadget, tenant_gadget = tables
    async with context(actor=SYSTEM, org=None) as ctx:
        ctx.session.add_all([gadget(name="a"), gadget(name="b"), gadget(name="c", serial="X")])
        organization = Organization(name="Acme", slug="acme")
        ctx.session.add(organization)
    async with context(actor=SYSTEM, org=organization.id) as ctx:
        ctx.session.add_all([tenant_gadget(), tenant_gadget(), tenant_gadget(serial="X")])
    async with context(actor=SYSTEM, org=None):
        assert len(await gadget.query().get()) == 3
    with pytest.raises(InvalidInput) as duplicate:
        async with context(actor=SYSTEM, org=None) as ctx:
            ctx.session.add(gadget(name="d", serial="X"))
    assert duplicate.value.database is not None and duplicate.value.database.error == "IntegrityError"
    with pytest.raises(InvalidInput) as duplicate:
        async with context(actor=SYSTEM, org=organization.id) as ctx:
            ctx.session.add(tenant_gadget(serial="X"))
    assert duplicate.value.database is not None and duplicate.value.database.error == "IntegrityError"


async def test_the_live_database_matches_the_models(database: Database, tables: Any) -> None:
    """Autogenerate finds nothing to change after `create_all`: the filtered index reflects as declared."""

    def differences(conn: sa.Connection) -> list[Any]:
        def ours(obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any) -> bool:
            table = obj if type_ == "table" else getattr(obj, "table", None)
            return table is None or getattr(table, "name", None) in TABLES

        context_ = MigrationContext.configure(conn, opts={"compare_type": compare_type, "include_object": ours})
        return compare_metadata(context_, registry.metadata)

    async with database.engine.connect() as conn:
        diffs = await conn.run_sync(differences)
    assert diffs == []


def test_sql_server_filters_the_index_and_migrations_render_it(models: Any) -> None:
    for name in TABLES:
        table = registry.metadata.tables[name]
        assert not [c for c in table.constraints if isinstance(c, sa.UniqueConstraint)]
        [index] = [i for i in table.indexes if i.unique]
        on_mssql = str(CreateIndex(index).compile(dialect=mssql.dialect()))
        assert on_mssql.endswith("WHERE serial IS NOT NULL"), on_mssql
        for dialect in (postgresql.dialect(), mysql.dialect(), sqlite.dialect()):
            assert "WHERE" not in str(CreateIndex(index).compile(dialect=dialect))

        code = render_python_code(
            ops.UpgradeOps(ops=[ops.CreateIndexOp.from_index(index)]),
            render_item=render_item,
            migration_context=MigrationContext.configure(dialect_name="sqlite"),
        )
        assert "unique=True" in code and "mssql_where=sa.text('serial IS NOT NULL')" in code, code


def test_a_required_unique_column_keeps_its_unique_constraint() -> None:
    registry.configure(features=ALL)
    users = registry.metadata.tables["users"]
    assert [c.name for c in users.constraints if isinstance(c, sa.UniqueConstraint)] == ["uq_users_email"]


def test_turning_organizations_on_swaps_the_filtered_index_for_the_tenant_one(models: Any) -> None:
    from bast.organizations import backfill

    before = backfill._tables(ALL - {"organizations"})  # pyright: ignore[reportPrivateUsage]
    after = backfill._tables(ALL)  # pyright: ignore[reportPrivateUsage]
    registry.configure(features=ALL)
    old, new = before["tenant_gadgets"], after["tenant_gadgets"]
    added = backfill._constraints_added(old, new)  # pyright: ignore[reportPrivateUsage]
    dropped = [op.index_name for op in added if isinstance(op, ops.DropIndexOp)]
    created = [op.index_name for op in added if isinstance(op, ops.CreateIndexOp)]
    assert "uq_tenant_gadgets_serial" in dropped and "uq_tenant_gadgets_organization_id_serial" in created
    removed = backfill._constraints_removed(old, new)  # pyright: ignore[reportPrivateUsage]
    assert "uq_tenant_gadgets_serial" in [op.index_name for op in removed if isinstance(op, ops.CreateIndexOp)]


@pytest.mark.parametrize("written_on", ["sqlite", "postgresql", "mysql"])
async def test_a_reserved_column_name_s_filter_works_whatever_database_wrote_the_migration(
    database: Database, written_on: str
) -> None:
    """Cody N-1: the filter was written in the authoring database's quoting (`key` on MySQL, "key" on
    SQLite), which SQL Server rejects or misreads. It is written for SQL Server, the one database that
    reads it: `[key] IS NOT NULL`. The migration is then run on the live database."""
    import sqlalchemy as sa
    from alembic.operations import Operations

    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Plan(Model):
            key: str | None = field(unique=True, max_length=40, default=None)

            class Meta:
                global_model = True

        registry.configure(features=ALL)
        table = registry.metadata.tables["plans"]
        [index] = [i for i in table.indexes if i.unique]
        assert str(CreateIndex(index).compile(dialect=mssql.dialect())).endswith("WHERE [key] IS NOT NULL")
        code = render_python_code(
            ops.UpgradeOps(ops=[ops.CreateTableOp.from_table(table), ops.CreateIndexOp.from_index(index)]),
            render_item=render_item,
            migration_context=MigrationContext.configure(dialect_name=written_on),
        )
        assert "mssql_where=sa.text('[key] IS NOT NULL')" in code, code

        def run(conn: sa.Connection) -> None:
            from sqlalchemy.dialects import mssql as mssql_module, mysql as mysql_module, oracle  # noqa: F401

            with Operations.context(MigrationContext.configure(conn)) as op:
                exec(  # noqa: S102  (the code autogenerate wrote)
                    "\n".join(line[4:] for line in code.splitlines()),
                    {"op": op, "sa": sa, "mssql": mssql_module, "mysql": mysql_module, "oracle": oracle, "Text": sa.Text},
                )
            conn.execute(sa.text("INSERT INTO plans (created_at, updated_at) VALUES (CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
            conn.execute(sa.text("INSERT INTO plans (created_at, updated_at) VALUES (CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))

        try:
            async with database.engine.begin() as conn:
                await conn.run_sync(run)
            async with database.engine.connect() as conn:
                assert (await conn.execute(sa.text("SELECT COUNT(*) FROM plans"))).scalar_one() == 2
        finally:
            async with database.engine.begin() as conn:
                await conn.execute(sa.text("DROP TABLE plans"))


# `_bast_unique_together` names a column the features leave out (build_table).


def _unique_sets(table_name: str) -> set[tuple[str, ...]]:
    table = registry.metadata.tables[table_name]
    keys = {tuple(c.name for c in uq.columns) for uq in table.constraints if isinstance(uq, sa.UniqueConstraint)}
    keys |= {tuple(c.name for c in ix.columns) for ix in table.indexes if ix.unique}
    return keys


def test_unique_together_drops_organization_id_when_organizations_is_off() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class ScopedNote(Model):
            owner_id: int
            organization: "Organization" = field(requires="organizations")
            label: str = field(max_length=50)

            _bast_unique_together = (("owner_id", "organization_id", "label"),)

            class Meta:
                global_model = True

        registry.configure(features=ALL)
        assert ("owner_id", "organization_id", "label") in _unique_sets("scoped_notes")
        registry.configure(features=frozenset({"database"}))
        keys = _unique_sets("scoped_notes")
        assert ("owner_id", "label") in keys
        assert not any("organization_id" in key for key in keys)


def test_unique_together_still_raises_for_any_other_removed_column() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class FlaggedNote(Model):
            owner_id: int
            label: str = field(max_length=50)
            region: str | None = field(requires="organizations", max_length=20, default=None)

            _bast_unique_together = (("owner_id", "region", "label"),)

            class Meta:
                global_model = True

        registry.configure(features=ALL)
        with pytest.raises(KeyError, match="region"):
            registry.configure(features=frozenset({"database"}))


def test_unique_together_left_empty_by_the_drop_is_a_configuration_error() -> None:
    from bast.errors import ConfigurationError

    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class EmptyKeyNote(Model):
            organization: "Organization" = field(requires="organizations")
            label: str = field(max_length=50)

            _bast_unique_together = (("organization_id",),)

            class Meta:
                global_model = True

        registry.configure(features=ALL)
        with pytest.raises(ConfigurationError, match="organization_id"):
            registry.configure(features=frozenset({"database"}))
