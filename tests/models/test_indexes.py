"""`_bast_indexes`: extra (non-unique) indexes a built-in model declares, optionally partial to the rows where
one column is NULL, the same in `create_all` and in a migration on every database."""

from typing import Any, ClassVar

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata, render_python_code
from alembic.migration import MigrationContext
from alembic.operations import Operations, ops
from sqlalchemy.dialects import mssql, mysql, postgresql, sqlite
from sqlalchemy.schema import CreateIndex

from bast import Model, field
from bast.database import Database
from bast.errors import ConfigurationError
from bast.models import registry
from bast.models.migrate import compare_type, render_item
from bast.organizations import Organization
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

ALL = frozenset(ALL_FEATURES)
Indexes = tuple[tuple[tuple[str, ...], str | None], ...]


@pytest.fixture
def inbox() -> Any:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Letter(Model):
            organization: "Organization | None" = field(requires="organizations")
            owner_id: int
            key: str = field(max_length=20)
            opened_at: str | None = field(max_length=40, default=None)

            _bast_indexes: ClassVar[Indexes] = ((("owner_id", "id"), None), (("owner_id", "id", "organization_id"), "opened_at"))

            class Meta:
                global_model = True

        yield Letter


def _indexes(table: sa.Table) -> dict[str, sa.Index]:
    return {index.name: index for index in table.indexes if index.name and not index.unique}  # pyright: ignore[reportReturnType]


def test_the_indexes_are_built_named_by_their_columns_and_filter(inbox: Any) -> None:
    registry.configure(features=ALL)
    found = _indexes(registry.metadata.tables["letters"])
    plain = found["ix_letters_owner_id_id"]
    partial = found["ix_letters_owner_id_id_organization_id_opened_at_null"]
    assert [c.name for c in plain.columns] == ["owner_id", "id"]
    assert [c.name for c in partial.columns] == ["owner_id", "id", "organization_id"]
    for dialect in (postgresql.dialect(), sqlite.dialect(), mssql.dialect(), mysql.dialect()):
        assert "WHERE" not in str(CreateIndex(plain).compile(dialect=dialect))
    assert str(CreateIndex(partial).compile(dialect=postgresql.dialect())).endswith('WHERE "opened_at" IS NULL')
    assert str(CreateIndex(partial).compile(dialect=sqlite.dialect())).endswith('WHERE "opened_at" IS NULL')
    assert str(CreateIndex(partial).compile(dialect=mssql.dialect())).endswith("WHERE opened_at IS NULL")
    assert "WHERE" not in str(CreateIndex(partial).compile(dialect=mysql.dialect()))  # MySQL indexes every row


def test_organization_id_is_left_out_without_the_organizations_feature(inbox: Any) -> None:
    registry.configure(features=frozenset({"database"}))
    found = _indexes(registry.metadata.tables["letters"])
    assert [c.name for c in found["ix_letters_owner_id_id_opened_at_null"].columns] == ["owner_id", "id"]
    assert "ix_letters_owner_id_id" in found


def test_an_index_left_empty_by_the_drop_is_a_configuration_error() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Scoped(Model):  # pyright: ignore[reportUnusedClass]
            organization: "Organization" = field(requires="organizations")

            _bast_indexes: ClassVar[Indexes] = ((("organization_id",), None),)

            class Meta:
                global_model = True

        registry.configure(features=ALL)
        with pytest.raises(ConfigurationError, match="_bast_indexes"):
            registry.configure(features=frozenset({"database"}))


def test_an_index_name_longer_than_postgresql_allows_is_a_configuration_error() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Wordy(Model):  # pyright: ignore[reportUnusedClass]
            a_rather_long_column_name: int
            another_rather_long_column_name: int

            _bast_indexes: ClassVar[Indexes] = ((("a_rather_long_column_name", "another_rather_long_column_name"), None),)

            class Meta:
                global_model = True

        with pytest.raises(ConfigurationError, match="63"):
            registry.configure(features=ALL)


def _render(table: sa.Table, written_on: str) -> str:
    return render_python_code(
        ops.UpgradeOps(
            ops=[ops.CreateTableOp.from_table(table), *(ops.CreateIndexOp.from_index(i) for i in table.indexes)]
        ),
        render_item=render_item,
        migration_context=MigrationContext.configure(dialect_name=written_on),
    )


@pytest.mark.parametrize("written_on", ["sqlite", "postgresql", "mysql", "mssql"])
def test_a_migration_writes_the_filter_for_every_database_whatever_wrote_it(inbox: Any, written_on: str) -> None:
    registry.configure(features=ALL)
    code = _render(registry.metadata.tables["letters"], written_on)
    assert "postgresql_where=sa.text('\"opened_at\" IS NULL')" in code, code
    assert "sqlite_where=sa.text('\"opened_at\" IS NULL')" in code, code
    assert "mssql_where=sa.text('opened_at IS NULL')" in code, code


@pytest.mark.parametrize("written_on", ["sqlite", "postgresql", "mysql"])
async def test_the_migration_runs_on_the_live_database_and_matches_the_models(
    database: Database, inbox: Any, written_on: str
) -> None:
    registry.configure(features=ALL)
    table = registry.metadata.tables["letters"]
    code = _render(table, written_on)

    def run(conn: sa.Connection) -> list[Any]:
        with Operations.context(MigrationContext.configure(conn)) as op:
            from sqlalchemy.dialects import mssql as mssql_module, mysql as mysql_module, oracle

            exec(  # noqa: S102  (the code autogenerate wrote)
                "\n".join(line[4:] for line in code.splitlines()),
                {"op": op, "sa": sa, "mssql": mssql_module, "mysql": mysql_module, "oracle": oracle},
            )

        def ours(obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any) -> bool:
            owner = obj if type_ == "table" else getattr(obj, "table", None)
            return owner is None or getattr(owner, "name", None) == "letters"

        context_ = MigrationContext.configure(conn, opts={"compare_type": compare_type, "include_object": ours})
        return compare_metadata(context_, registry.metadata)

    try:
        async with database.engine.begin() as conn:
            diffs = await conn.run_sync(run)
        assert diffs == []
    finally:
        async with database.engine.begin() as conn:
            await conn.execute(sa.text("DROP TABLE letters"))


def test_in_app_notifications_index_the_list_and_the_unread_count() -> None:
    import bast.notifications.models  # noqa: F401  # pyright: ignore[reportUnusedImport]  (declares the model)

    registry.configure(features=frozenset((*ALL_FEATURES, "notifications")))
    found = _indexes(registry.metadata.tables["in_app_notifications"])
    latest = found["ix_in_app_notifications_user_id_id_organization_id"]  # the newest id, per organization
    assert [c.name for c in latest.columns] == ["user_id", "id", "organization_id"]
    assert "WHERE" not in str(CreateIndex(latest).compile(dialect=postgresql.dialect()))
    unread = found["ix_in_app_notifications_user_id_id_organization_id_read_at_null"]
    assert [c.name for c in unread.columns] == ["user_id", "id", "organization_id"]
    assert str(CreateIndex(unread).compile(dialect=postgresql.dialect())).endswith('WHERE "read_at" IS NULL')
