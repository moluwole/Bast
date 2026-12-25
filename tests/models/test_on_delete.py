"""ON DELETE on a belongs-to (17tnw2bu798, gap G33): `field(on_delete="set_null" | "cascade" | "restrict")`.

The declaration is checked when the class is created: `set_null` needs an optional belongs-to, only the three
values are accepted, and only a belongs-to takes the option.
"""

import io
from collections.abc import Callable, Iterator
from types import SimpleNamespace

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
import sqlalchemy as sa
from sqlalchemy.dialects import mssql, mysql, oracle, postgresql
from sqlalchemy.schema import AddConstraint, CreateTable

from bast import HasMany, Model, field
from bast.auth import User
from bast.database import Database
from bast.errors import ConfigurationError
from bast.models import registry
from bast.models.migrate import read_sql_server_no_action
from bast.models.on_delete import Blocker, Referrer
from bast.organizations import Organization
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

ALL = frozenset(ALL_FEATURES)


@pytest.fixture(autouse=True)
def snapshot() -> Iterator[None]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        yield


def test_set_null_on_an_optional_belongs_to_is_recorded() -> None:
    class OdNotebook(Model):
        title: str

    class OdNote(Model):
        notebook: OdNotebook | None = field(on_delete="set_null")

    assert OdNote.__bast__.declared_relations["notebook"].on_delete == "set_null"


@pytest.mark.parametrize("action", ["set_null", "cascade", "restrict"])
def test_each_value_is_recorded(action: str) -> None:
    class OdShelf(Model):
        title: str

    class OdBook(Model):
        shelf: OdShelf | None = field(on_delete=action)  # pyright: ignore[reportArgumentType]

    assert OdBook.__bast__.declared_relations["shelf"].on_delete == action


def test_the_default_records_none() -> None:
    class OdShelf(Model):
        title: str

    class OdBook(Model):
        shelf: OdShelf

    assert OdBook.__bast__.declared_relations["shelf"].on_delete is None


def test_set_null_on_a_required_belongs_to_is_refused() -> None:
    class Notebook(Model):
        title: str

    with pytest.raises(ConfigurationError, match=r"Note\.notebook: on_delete='set_null' needs an optional belongs-to") as caught:

        class Note(Model):  # pyright: ignore[reportUnusedClass]
            notebook: Notebook = field(on_delete="set_null")

    assert "| None" in str(caught.value)


def test_an_unknown_value_is_refused() -> None:
    class OdShelf(Model):
        title: str

    with pytest.raises(ConfigurationError, match="OdBook.shelf") as caught:

        class OdBook(Model):  # pyright: ignore[reportUnusedClass]
            shelf: OdShelf | None = field(on_delete="nullify")  # pyright: ignore[reportArgumentType]

    for value in ("set_null", "cascade", "restrict"):
        assert value in str(caught.value)


def test_on_delete_on_a_plain_field_is_refused() -> None:
    with pytest.raises(ConfigurationError, match=r"OdThing\.name: .*only for a belongs-to"):

        class OdThing(Model):  # pyright: ignore[reportUnusedClass]
            name: str = field(on_delete="cascade")


def test_on_delete_on_an_annotated_id_column_is_refused() -> None:
    class OdShelf(Model):
        title: str

    with pytest.raises(ConfigurationError, match="only for a belongs-to"):

        class OdBook(Model):  # pyright: ignore[reportUnusedClass]
            shelf: OdShelf | None
            shelf_id: int | None = field(on_delete="set_null")


def test_on_delete_on_has_many_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="a HasMany relation takes no default or options"):

        class OdShelf(Model):  # pyright: ignore[reportUnusedClass]
            books: HasMany["OdBook"] = field(on_delete="cascade")


def test_an_abstract_base_passes_it_to_each_child() -> None:
    class OdUser(Model):
        name: str

    class OdStamped(Model, abstract=True):
        created_by: OdUser | None = field(on_delete="set_null")

    class OdProduct(OdStamped):
        name: str

    class OdOrder(OdStamped):
        total: int

    for child in (OdProduct, OdOrder):
        assert child.__bast__.declared_relations["created_by"].on_delete == "set_null"


# --- The foreign key and its DDL (Task 2) ---


def _stamped() -> dict[str, type[Model]]:
    """Mayventory's shape: two set_null stamps to one table, plus a set_null self-reference."""

    class OdAuthor(Model):
        name: str

        class Meta:
            global_model = True

    class OdEntry(Model):
        title: str
        created_by: OdAuthor | None = field(on_delete="set_null")
        updated_by: OdAuthor | None = field(on_delete="set_null")
        parent: "OdEntry | None" = field(on_delete="set_null")

        class Meta:
            global_model = True

    registry.configure(features=ALL)
    return {"author": OdAuthor, "entry": OdEntry}


def _foreign_key(model: type[Model], column: str) -> sa.ForeignKeyConstraint:
    [constraint] = [
        constraint
        for constraint in model.__table__.constraints
        if isinstance(constraint, sa.ForeignKeyConstraint) and constraint.column_keys == [column]
    ]
    return constraint


@pytest.mark.parametrize(
    ("action", "clause"), [("set_null", "SET NULL"), ("cascade", "CASCADE"), ("restrict", "RESTRICT"), (None, None)]
)
def test_the_foreign_key_carries_the_clause(action: str | None, clause: str | None) -> None:
    class OdShelf(Model):
        title: str

        class Meta:
            global_model = True

    class OdBook(Model):
        shelf: OdShelf | None = field(on_delete=action)  # pyright: ignore[reportArgumentType]

        class Meta:
            global_model = True

    registry.configure(features=ALL)
    assert _foreign_key(OdBook, "shelf_id").ondelete == clause


def test_sql_server_ddl_leaves_it_out_and_postgres_keeps_it() -> None:
    entry = _stamped()["entry"]
    table = entry.__table__
    assert "ON DELETE" not in str(CreateTable(table).compile(dialect=mssql.dialect()))
    assert str(CreateTable(table).compile(dialect=postgresql.dialect())).count("ON DELETE SET NULL") == 3
    fk = _foreign_key(entry, "created_by_id")
    assert "ON DELETE" not in str(AddConstraint(fk).compile(dialect=mssql.dialect()))
    assert "ON DELETE SET NULL" in str(AddConstraint(fk).compile(dialect=mysql.dialect()))
    assert fk.ondelete == "SET NULL"  # the metadata's own constraint is unchanged


@pytest.mark.parametrize(("action", "kept"), [("restrict", False), ("cascade", True), ("set_null", True)])
def test_oracle_drops_only_restrict(action: str, kept: bool) -> None:
    class OdShelf(Model):
        title: str

        class Meta:
            global_model = True

    class OdBook(Model):
        shelf: OdShelf | None = field(on_delete=action)  # pyright: ignore[reportArgumentType]

        class Meta:
            global_model = True

    registry.configure(features=ALL)
    ddl = str(CreateTable(OdBook.__table__).compile(dialect=oracle.dialect()))
    assert ("ON DELETE" in ddl) is kept
    assert _foreign_key(OdBook, "shelf_id").ondelete is not None


def test_referrers_are_indexed_on_the_target() -> None:
    shapes = _stamped()
    author, entry = shapes["author"], shapes["entry"]
    assert author.__bast__.referrers == (
        Referrer(model=entry, column="created_by_id", action="set_null"),
        Referrer(model=entry, column="updated_by_id", action="set_null"),
    )
    assert entry.__bast__.referrers == (Referrer(model=entry, column="parent_id", action="set_null"),)


def test_a_relation_without_on_delete_is_not_a_referrer() -> None:
    class OdShelf(Model):
        title: str

        class Meta:
            global_model = True

    class OdBook(Model):  # pyright: ignore[reportUnusedClass]
        shelf: OdShelf | None

        class Meta:
            global_model = True

    registry.configure(features=ALL)
    assert OdShelf.__bast__.referrers == ()


def test_a_target_configured_earlier_gets_its_referrers() -> None:
    class OdShelf(Model):
        title: str

        class Meta:
            global_model = True

    registry.configure(features=ALL)
    assert OdShelf.__bast__.referrers == ()

    class OdBook(Model):
        shelf: OdShelf | None = field(on_delete="cascade")

        class Meta:
            global_model = True

    registry.configure(features=ALL)
    assert OdShelf.__bast__.referrers == (Referrer(model=OdBook, column="shelf_id", action="cascade"),)


def test_a_relation_whose_feature_is_off_is_not_a_referrer() -> None:
    class OdShelf(Model):
        title: str

        class Meta:
            global_model = True

    class OdBook(Model):
        shelf: OdShelf | None = field(on_delete="set_null", requires="audit")

        class Meta:
            global_model = True

    registry.configure(features=ALL)
    assert OdShelf.__bast__.referrers == (Referrer(model=OdBook, column="shelf_id", action="set_null"),)
    registry.configure(features=ALL - {"audit"})
    try:
        assert OdShelf.__bast__.referrers == ()
        assert "shelf_id" not in OdBook.__table__.c
    finally:
        registry.configure(features=ALL)


def _blockers(model: type[Model]) -> set[tuple[str, str]]:
    return {(blocker.model.__name__, blocker.column) for blocker in model.__bast__.blockers}


def test_blockers_are_the_foreign_keys_that_refuse_the_targets_delete() -> None:
    """The default and `restrict`; not set_null or cascade, which act instead."""

    class BlkShelf(Model):
        title: str

        class Meta:
            global_model = True

    class BlkBook(Model):
        shelf: BlkShelf | None
        kept_on: BlkShelf | None = field(on_delete="restrict")
        seen_on: BlkShelf | None = field(on_delete="set_null")
        filed_on: BlkShelf | None = field(on_delete="cascade")

        class Meta:
            global_model = True

    registry.configure(features=ALL)
    assert BlkShelf.__bast__.blockers == (Blocker(BlkBook, "kept_on_id"), Blocker(BlkBook, "shelf_id"))
    assert BlkBook.__bast__.blockers == ()


def test_a_tenant_models_organization_id_blocks_its_organization() -> None:
    """`organization_id` is a plain foreign key, not a relation: the referrers never list it."""

    class BlkLedger(Model):  # pyright: ignore[reportUnusedClass]
        title: str

    registry.configure(features=ALL)
    assert ("BlkLedger", "organization_id") in _blockers(Organization)
    assert ("Membership", "user_id") in _blockers(User)


def test_a_target_configured_earlier_gets_its_blockers_and_starting_over_forgets_them() -> None:
    class BlkShelf(Model):
        title: str

        class Meta:
            global_model = True

    registry.configure(features=ALL)
    assert BlkShelf.__bast__.blockers == ()

    class BlkBook(Model):  # pyright: ignore[reportUnusedClass]
        shelf: BlkShelf | None = field(requires="audit")

        class Meta:
            global_model = True

    registry.configure(features=ALL)
    assert _blockers(BlkShelf) == {("BlkBook", "shelf_id")}
    registry.configure(features=ALL - {"audit"})
    try:
        assert BlkShelf.__bast__.blockers == ()
    finally:
        registry.configure(features=ALL)


async def test_created_tables_on_the_test_database(database: Database) -> None:
    """`create_all` takes two set_null stamps to one table and a self-reference: on SQL Server too, where the
    clause would be error 1785 ("may cause cycles or multiple cascade paths")."""
    shapes = _stamped()
    tables = [shapes["author"].__table__, shapes["entry"].__table__]
    async with database.engine.begin() as conn:
        await conn.run_sync(lambda sync: registry.metadata.create_all(sync, tables=tables))
    try:
        async with database.engine.connect() as conn:
            names = await conn.run_sync(lambda sync: sa.inspect(sync).get_table_names())
        assert {"od_authors", "od_entries"} <= set(names)
    finally:
        async with database.engine.begin() as conn:
            await conn.run_sync(lambda sync: registry.metadata.drop_all(sync, tables=tables))


def test_a_tenant_cascade_from_a_global_target_is_refused() -> None:
    """Deleting the global record would delete every organization's rows that point at it, whoever deletes."""

    class OdCategory(Model):
        name: str

        class Meta:
            global_model = True

    class OdProduct(Model):  # pyright: ignore[reportUnusedClass]  (a tenant model)
        name: str
        category: OdCategory | None = field(on_delete="cascade")

    with pytest.raises(ConfigurationError, match=r"OdProduct\.category") as caught:
        registry.configure(features=ALL)
    message = str(caught.value)
    assert "other organizations" in message and "set_null" in message and "restrict" in message


@pytest.mark.parametrize("action", ["set_null", "restrict"])
def test_a_tenant_set_null_or_restrict_from_a_global_target_is_accepted(action: str) -> None:
    class OdCategory(Model):
        name: str

        class Meta:
            global_model = True

    class OdProduct(Model):
        name: str
        category: OdCategory | None = field(on_delete=action)  # pyright: ignore[reportArgumentType]

    registry.configure(features=ALL)
    assert OdProduct.__bast__.relations["category"].on_delete == action


def test_a_tenant_cascade_from_a_global_target_is_accepted_without_organizations() -> None:
    class OdCategory(Model):
        name: str

        class Meta:
            global_model = True

    class OdProduct(Model):
        name: str
        category: OdCategory | None = field(on_delete="cascade")

    registry.configure(features=ALL - {"organizations"})  # the snapshot's exit starts over
    assert OdProduct.__bast__.relations["category"].on_delete == "cascade"


def _offline_mssql(build: "Callable[[Operations], None]") -> str:
    """The SQL Server DDL of migration operations, compiled offline (as `migration:run --sql` would)."""
    buffer = io.StringIO()
    migration = MigrationContext.configure(dialect_name="mssql", opts={"as_sql": True, "output_buffer": buffer})
    build(Operations(migration))
    return buffer.getvalue()


def test_sql_server_strips_a_hand_made_keys_clause_too() -> None:
    """On SQL Server no foreign key keeps an ON DELETE, the app's own included: a revision is replayed against
    the models of the moment, so whose key it is cannot be told reliably, and a kept clause can be refused
    (error 1785). Leaving it out fails closed: NO ACTION refuses the delete, it never widens it."""
    _stamped()
    hand = sa.MetaData()
    sa.Table("od_hand_parents", hand, sa.Column("id", sa.Integer, primary_key=True))
    table = sa.Table(
        "od_hand_rows",
        hand,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("parent_id", sa.Integer),
        sa.ForeignKeyConstraint(["parent_id"], ["od_hand_parents.id"], ondelete="CASCADE"),
    )
    ddl = str(CreateTable(table).compile(dialect=mssql.dialect()))
    assert "FOREIGN KEY" in ddl and "ON DELETE" not in ddl
    assert "ON DELETE CASCADE" in str(CreateTable(table).compile(dialect=postgresql.dialect()))
    for clause in ("CASCADE", "SET NULL", "RESTRICT"):
        sql = _offline_mssql(
            lambda op, clause=clause: op.create_foreign_key(
                "fk_hand", "od_hand_rows", "od_hand_parents", ["parent_id"], ["id"], ondelete=clause
            )
        )
        assert "FOREIGN KEY" in sql and "ON DELETE" not in sql


def test_sql_server_strips_bast_keys_in_a_migration() -> None:
    _stamped()
    sql = _offline_mssql(
        lambda op: op.create_foreign_key(
            "fk_stamp", "od_entries", "od_authors", ["created_by_id"], ["id"], ondelete="SET NULL"
        )
    )
    assert "FOREIGN KEY" in sql and "ON DELETE" not in sql
    sql = _offline_mssql(
        lambda op: op.create_table(
            "od_entries",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("parent_id", sa.Integer),
            sa.ForeignKeyConstraint(["parent_id"], ["od_entries.id"], ondelete="SET NULL"),
        )
    )
    assert "FOREIGN KEY" in sql and "ON DELETE" not in sql


def _keys(ondelete: str | None) -> sa.ForeignKeyConstraint:
    meta = sa.MetaData()
    sa.Table("od_parents", meta, sa.Column("id", sa.Integer, primary_key=True))
    fk = sa.ForeignKeyConstraint(["parent_id"], ["od_parents.id"], ondelete=ondelete)
    sa.Table("od_rows", meta, sa.Column("id", sa.Integer, primary_key=True), sa.Column("parent_id", sa.Integer), fk)
    return fk


@pytest.mark.parametrize(
    ("database", "declared", "read_as"),
    [
        ("oracle", "RESTRICT", "RESTRICT"),  # Oracle holds no RESTRICT: its NO ACTION is what the model asks for
        ("oracle", "SET NULL", None),  # Oracle holds SET NULL: a key without it is a real change
        ("oracle", "CASCADE", None),
        ("mssql", "SET NULL", "SET NULL"),
        ("mssql", "RESTRICT", "RESTRICT"),
    ],
)
def test_autogenerate_reads_a_left_out_clause_as_declared(database: str, declared: str, read_as: str | None) -> None:
    migration = MigrationContext.configure(dialect_name=database)
    read_sql_server_no_action(SimpleNamespace(migration_context=migration), None, None)
    reflected, model = _keys(None), _keys(declared)
    migration.impl.correct_for_autogen_foreignkeys({reflected}, {model})
    assert reflected.ondelete == read_as
