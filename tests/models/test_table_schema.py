"""`Meta.indexes`, `Meta.checks`, `Meta.triggers` and `Meta.external`: table-level schema a model declares
(ticket 17tnw2bu3a6). Declaration, the table built from it, and the DDL each database gets or refuses."""

from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import mssql, mysql, postgresql, sqlite
from sqlalchemy.exc import CompileError
from sqlalchemy.schema import CreateIndex, CreateTable

from bast import Check, Index, Lower, Model, Trigger, field
from bast.errors import ConfigurationError
from bast.models import registry
from bast.models.ddl import schema_object
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

ALL = frozenset(ALL_FEATURES)
LIVE = {"postgresql": "is_deleted = false", "sqlite": "is_deleted = 0", "mssql": "is_deleted = 0"}
DIALECTS: dict[str, Any] = {
    "postgresql": postgresql.dialect(),
    "sqlite": sqlite.dialect(),
    "mysql": mysql.dialect(),
    "mariadb": mysql.dialect(is_mariadb=True),
    "mssql": mssql.dialect(),
}


@pytest.fixture
def snapshot() -> Any:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        yield


def _product(**meta: Any) -> type[Model]:
    namespace: dict[str, Any] = {
        "__annotations__": {"name": str, "sku": "str | None", "rate": int, "is_deleted": bool},
        "name": field(max_length=200),
        "sku": field(max_length=40, default=None),
        "is_deleted": False,
        "Meta": type("Meta", (), meta),
    }
    return type("Product", (Model,), namespace)


def _index(table: sa.Table, name: str) -> sa.Index:
    [found] = [index for index in table.indexes if index.name == name]
    return found


def _ddl(index: sa.Index, dialect: str) -> str:
    return str(CreateIndex(index).compile(dialect=DIALECTS[dialect]))


def test_a_partial_lower_unique_index_puts_organization_id_first(snapshot: Any) -> None:
    _product(indexes=[Index(Lower("name"), unique=True, where=LIVE)])
    registry.configure(features=ALL)
    table = registry.metadata.tables["products"]
    index = _index(table, "uq_products_organization_id_lower_name")
    assert index.unique
    assert _ddl(index, "postgresql") == (
        "CREATE UNIQUE INDEX uq_products_organization_id_lower_name ON products "
        "(organization_id, lower(name)) WHERE is_deleted = false"
    )
    assert _ddl(index, "sqlite").endswith("(organization_id, lower(name)) WHERE is_deleted = 0")


def test_a_composite_index_on_a_global_model_keeps_its_columns(snapshot: Any) -> None:
    _product(global_model=True, indexes=[Index("sku", "name")])
    registry.configure(features=ALL)
    index = _index(registry.metadata.tables["products"], "ix_products_sku_name")
    assert not index.unique
    for dialect in DIALECTS:
        assert _ddl(index, dialect).endswith("ON products (sku, name)")


def test_a_named_index_keeps_its_name(snapshot: Any) -> None:
    _product(indexes=[Index("sku", name="ix_products_by_sku")])
    registry.configure(features=ALL)
    assert _index(registry.metadata.tables["products"], "ix_products_by_sku") is not None


def test_sql_server_filters_a_unique_index_on_nullable_columns(snapshot: Any) -> None:
    _product(indexes=[Index("sku", unique=True, where=LIVE)])
    registry.configure(features=ALL)
    index = _index(registry.metadata.tables["products"], "uq_products_organization_id_sku")
    assert _ddl(index, "mssql").endswith("WHERE (is_deleted = 0) AND sku IS NOT NULL")


def test_rows_whose_unique_columns_are_null_do_not_collide(snapshot: Any) -> None:
    # Every database but SQL Server already lets NULLs repeat in a unique index; SQL Server gets IS NOT NULL above.
    _product(global_model=True, indexes=[Index("sku", "name", unique=True)])
    registry.configure(features=ALL)
    engine = sa.create_engine("sqlite://")
    table = registry.metadata.tables["products"]
    with engine.begin() as conn:
        table.create(conn)
        insert = table.insert()
        conn.execute(insert, [{"name": "Widget", "sku": None, "rate": 0, "is_deleted": False}] * 2)
        conn.execute(insert, {"name": "Widget", "sku": "W1", "rate": 0, "is_deleted": False})
        with pytest.raises(sa.exc.IntegrityError):
            conn.execute(insert, {"name": "Widget", "sku": "W1", "rate": 0, "is_deleted": False})


@pytest.mark.parametrize("dialect", ["mysql", "mariadb"])
def test_mysql_and_mariadb_refuse_a_partial_unique_index(snapshot: Any, dialect: str) -> None:
    _product(indexes=[Index("sku", unique=True, where="is_deleted = 0")])
    registry.configure(features=ALL)
    index = _index(registry.metadata.tables["products"], "uq_products_organization_id_sku")
    with pytest.raises(CompileError, match="Product.Meta.indexes: uq_products_organization_id_sku: .*no partial indexes"):
        _ddl(index, dialect)


@pytest.mark.parametrize("dialect", ["mysql", "mariadb"])
def test_mysql_and_mariadb_index_every_row_of_a_partial_plain_index(snapshot: Any, dialect: str) -> None:
    _product(indexes=[Index("sku", where="is_deleted = 0")])
    registry.configure(features=ALL)
    index = _index(registry.metadata.tables["products"], "ix_products_organization_id_sku")
    assert _ddl(index, dialect).endswith("ON products (organization_id, sku)")


def test_mysql_writes_lower_as_a_functional_key_part(snapshot: Any) -> None:
    _product(indexes=[Index(Lower("name"), unique=True)])
    registry.configure(features=ALL)
    index = _index(registry.metadata.tables["products"], "uq_products_organization_id_lower_name")
    assert _ddl(index, "mysql").endswith("ON products (organization_id, (lower(name)))")


@pytest.mark.parametrize(("dialect", "reason"), [("mariadb", "MariaDB"), ("mssql", "SQL Server")])
def test_mariadb_and_sql_server_refuse_an_expression_index(snapshot: Any, dialect: str, reason: str) -> None:
    _product(indexes=[Index(Lower("name"), unique=True)])
    registry.configure(features=ALL)
    index = _index(registry.metadata.tables["products"], "uq_products_organization_id_lower_name")
    with pytest.raises(CompileError, match=f"{reason} has no expression indexes"):
        _ddl(index, dialect)


def test_a_dialect_the_where_leaves_out_is_refused(snapshot: Any) -> None:
    _product(indexes=[Index("sku", where={"postgresql": "is_deleted = false"})])
    registry.configure(features=ALL)
    index = _index(registry.metadata.tables["products"], "ix_products_organization_id_sku")
    with pytest.raises(CompileError, match="no SQL for sqlite"):
        _ddl(index, "sqlite")


def test_a_check_constraint_is_named_by_its_table(snapshot: Any) -> None:
    _product(checks=[Check("rate >= 0 AND rate <= 100", name="rate_range")])
    registry.configure(features=ALL)
    table = registry.metadata.tables["products"]
    [check] = [c for c in table.constraints if isinstance(c, sa.CheckConstraint) and c.name == "ck_products_rate_range"]
    for dialect in DIALECTS:
        assert "CONSTRAINT ck_products_rate_range CHECK (rate >= 0 AND rate <= 100)" in str(
            CreateTable(table).compile(dialect=DIALECTS[dialect])
        )
    assert schema_object(check) is not None


def test_a_check_written_per_database_compiles_per_database(snapshot: Any) -> None:
    _product(checks=[Check({"postgresql": "rate >= 0", "sqlite": "rate >= 0"}, name="rate_positive")])
    registry.configure(features=ALL)
    table = registry.metadata.tables["products"]
    assert "CHECK (rate >= 0)" in str(CreateTable(table).compile(dialect=DIALECTS["sqlite"]))
    with pytest.raises(CompileError, match="Product.Meta.checks: ck_products_rate_positive: no SQL for mssql"):
        CreateTable(table).compile(dialect=DIALECTS["mssql"])


def test_triggers_and_external_names_are_recorded(snapshot: Any) -> None:
    trigger = Trigger("products_append_only", create={"sqlite": "CREATE TRIGGER ..."}, drop={"sqlite": "DROP TRIGGER ..."})
    product = _product(triggers=[trigger], external=["ix_products_trgm"])
    registry.configure(features=ALL)
    info = product.__bast__
    assert info.triggers == (trigger,)
    assert info.external == ("ix_products_trgm",)


@pytest.mark.parametrize(
    ("meta", "message"),
    [
        ({"indexes": [Index("nope")]}, "Product.Meta.indexes: unknown field 'nope'"),
        ({"indexes": [Index(Lower("rate"))]}, "Lower\\('rate'\\) needs a str field"),
        ({"indexes": [Index("organization_id", "sku")]}, "organization_id is added first on a tenant model"),
        ({"indexes": [Index()]}, "an index needs at least one column"),
        ({"indexes": [Index("sku"), Index("sku")]}, "two indexes named ix_products_organization_id_sku"),
        ({"indexes": ["sku"]}, "Product.Meta.indexes must be a list of bast.Index"),
        ({"indexes": [Index("sku", where="")]}, "where must be SQL text"),
        ({"indexes": [Index("sku", where={"oracle": "x"})]}, "unknown database 'oracle'"),
        ({"indexes": [Index("sku", name="x" * 64)]}, "longer than 63 characters"),
        ({"checks": [Check("rate > 0", name="")]}, "Product.Meta.checks: a check needs a name"),
        ({"checks": [Check("rate > 0", name="a"), Check("rate < 9", name="a")]}, "two checks named a"),
        ({"checks": [Check("rate > 0", name="bad name")]}, "letters, digits and underscores"),
        ({"triggers": [Trigger("t", create={}, drop={})]}, "Product.Meta.triggers: t: create needs SQL"),
        ({"triggers": [Trigger("t", create="CREATE ...", drop={"sqlite": "DROP ..."})]}, "drop has no SQL for"),
        ({"external": "ix_x"}, "Product.Meta.external must be a list of names"),
        ({"external": ["uq_products_organization_id_sku"], "indexes": [Index("sku", unique=True)]}, "is declared"),
    ],
)
def test_a_bad_declaration_is_refused(snapshot: Any, meta: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        _product(**meta)
        registry.configure(features=ALL)
