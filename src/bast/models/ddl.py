"""The SQLAlchemy side of a model's table-level schema (`bast.models.table_schema`): its indexes, CHECK
constraints and triggers on the table `build_table` makes, and the DDL each database gets, or the refusal
where a database cannot have the form.

| form | PostgreSQL | SQLite | MySQL | MariaDB | SQL Server |
|---|---|---|---|---|---|
| partial (`where`), plain | yes | yes | every row indexed | every row indexed | filtered index |
| partial (`where`), unique | yes | yes | refused | refused | filtered index |
| `Lower(...)` | yes | yes | functional key part | refused | refused |
| CHECK | yes | yes | yes | yes | yes |

A refusal is a `CompileError` naming the model, the object and the reason, raised when the DDL is compiled for
that database: by `create_all`, and by a revision that runs there (`bast.models.migrate` compiles every
database's DDL when it writes one). `schema_object(...)` is each object's `SchemaObject`.
"""

from collections.abc import Callable
from weakref import WeakKeyDictionary
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import CheckConstraint, ColumnElement, Index, MetaData, Table, event, func, text
from sqlalchemy.dialects import mssql
from sqlalchemy.engine import Connection, Dialect
from sqlalchemy.exc import CompileError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.schema import CreateIndex, DropIndex
from sqlalchemy.sql.compiler import DDLCompiler, SQLCompiler

from bast.errors import ConfigurationError
from bast.models.table_schema import Index as TableIndex
from bast.models.table_schema import Lower, TableSchema, check_name_length, sql_text, statements

_OBJECTS: Final["WeakKeyDictionary[Any, SchemaObject]"] = WeakKeyDictionary()
_TABLES: Final["WeakKeyDictionary[Table, tuple[str, TableSchema]]"] = WeakKeyDictionary()
"""What Bast knows about the indexes, checks and tables it made from a model's `Meta`. Kept beside the objects, not
in their `info`, which Alembic writes into a revision."""


def schema_object(item: Any) -> "SchemaObject | None":
    """The `SchemaObject` of an index or check a model declared, or None for any other."""
    return _OBJECTS.get(item)


def table_schema_of(table: Table) -> "tuple[str, TableSchema] | None":
    """`(model name, TableSchema)` of a table built with a model's table-level schema, or None."""
    return _TABLES.get(table)


_SWITCHED_OFF: Final["WeakKeyDictionary[Table, tuple[tuple[Table, Index], ...]]"] = WeakKeyDictionary()


def switched_off_indexes(table: Table) -> tuple[tuple[Table, Index], ...]:
    """The indexes a setting leaves off `table` (`ORGANIZATION_OWNERS=many` leaves Membership's one-owner index),
    each on a copy of the table in a metadata of its own: a migration that finds one in the database drops it with
    Bast's statements for each database, and its downgrade creates it again (`bast.models.migrate`)."""
    return _SWITCHED_OFF.get(table, ())


def add_switched_off_index(
    model: str,
    table: Table,
    declared: "TableIndex",
    kept: Callable[[tuple[str, ...], str], tuple[str, ...]],
    *,
    tenant: bool,
    case_form: bool,
) -> None:
    """Record `declared` as an index a setting leaves off `table` (`switched_off_indexes`), built as
    `add_table_schema` would build it on the table."""
    name = str(declared.name)
    shadow = table.to_metadata(MetaData())
    add_table_schema(
        model, shadow, TableSchema(indexes=(declared,)), kept, tenant=tenant,
        case_form=frozenset({name}) if case_form else frozenset(),
    )
    index = next(index for index in shadow.indexes if index.name == name)
    _SWITCHED_OFF[table] = (*_SWITCHED_OFF.get(table, ()), (shadow, index))

_DATABASE_NAMES: Final = {
    "postgresql": "PostgreSQL",
    "sqlite": "SQLite",
    "mysql": "MySQL",
    "mariadb": "MariaDB",
    "mssql": "SQL Server",
}


def database_of(dialect: Dialect) -> str:
    """The name a per-database dict uses for `dialect`: `mariadb` for MariaDB, else the dialect's name."""
    if dialect.name == "mysql" and getattr(dialect, "is_mariadb", False):
        return "mariadb"
    return dialect.name


_TRIGGER_NAMES: Final = {
    "postgresql": (
        "SELECT t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE NOT t.tgisinternal AND c.relname = :table AND n.nspname = current_schema()"
    ),
    "sqlite": "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = :table",
    "mysql": (
        "SELECT TRIGGER_NAME FROM information_schema.TRIGGERS "
        "WHERE TRIGGER_SCHEMA = DATABASE() AND EVENT_OBJECT_TABLE = :table"
    ),
    "mssql": "SELECT name FROM sys.triggers WHERE parent_id = OBJECT_ID(:table)",
}


def trigger_names(connection: Connection, table: str) -> set[str]:
    """The names of the triggers the database has on `table`, as far as the connection's role may see them."""
    query = _TRIGGER_NAMES.get("mysql" if connection.dialect.name == "mariadb" else connection.dialect.name)
    if query is None:
        return set()
    return {str(row[0]) for row in connection.execute(text(query), {"table": table})}


@dataclass(frozen=True, slots=True)
class SchemaObject:
    """What `schema_object` says about an index or check a model declared: where (`Product.Meta.indexes`), whether
    it is unique, partial or over an expression."""

    where: str
    kind: str  # "index" or "check"
    unique: bool = False
    partial: bool = False
    expression: bool = False
    case_form: dict[str, str] | None = None
    """For MySQL and MariaDB, the index's `where` by database when it is written over `CASE WHEN <where> THEN
    <column> END` (NULL outside `where`, and NULLs repeat) instead of being refused. Only Bast's own one-owner index
    has it (`build_table`): MySQL a functional key part, MariaDB (no functional indexes) an invisible virtual
    column of the index's name with a unique index on it, added and dropped in one `ALTER TABLE`."""


class PortableSQL(ColumnElement[bool]):
    """SQL text written per database (`sql`, by `database_of` name), compiled as the compiling database's entry:
    a database `sql` leaves out is a `CompileError`. With `database`, that database's entry whatever database compiles
    it (an index's `postgresql_where` is only ever read by PostgreSQL). With `present`, the entry gets
    `AND col IS NOT NULL` for each name, quoted as SQL Server quotes (a filtered unique index on SQL Server, which
    counts NULL as one value)."""

    inherit_cache = False  # DDL only: never cached

    def __init__(
        self, where: str, sql: dict[str, str], *, database: str | None = None, present: tuple[str, ...] = ()
    ) -> None:
        self.where = where
        self.sql = sql
        self.database = database
        self.present = present


@compiles(PortableSQL)
def _portable_sql(element: PortableSQL, compiler: SQLCompiler, **_: Any) -> str:
    database = element.database or database_of(compiler.dialect)
    sql = element.sql.get(database)
    if sql is None:
        raise CompileError(f"{element.where}: no SQL for {database} (it has SQL for {', '.join(element.sql)})")
    if not element.present:
        return sql
    quote = _MSSQL_PREPARER.quote
    return f"({sql}) AND " + " AND ".join(f"{quote(name)} IS NOT NULL" for name in element.present)


_MSSQL_PREPARER: Final = mssql.dialect().identifier_preparer


def refusal(info: SchemaObject, name: str, database: str) -> str | None:
    """Why `database` cannot have the index or check `name` described by `info`, or None when it can."""
    if info.kind != "index":
        return None
    label = _DATABASE_NAMES.get(database, database)
    if info.expression and database in ("mariadb", "mssql"):
        return f"{info.where}: {name}: {label} has no expression indexes (Lower)"
    if info.unique and info.partial and database in ("mysql", "mariadb"):
        return f"{info.where}: {name}: {label} has no partial indexes, so a unique one would refuse rows it should allow"
    return None


@compiles(CreateIndex, "mysql")
@compiles(CreateIndex, "mssql")
def _create_index_or_refuse(element: CreateIndex, compiler: DDLCompiler, **kw: Any) -> str:
    """MySQL, MariaDB and SQL Server: a declared index they cannot have is refused (`refusal`); any other index
    compiles as it always does."""
    index = element.element
    info = schema_object(index)
    database = database_of(compiler.dialect)
    if info is not None and info.case_form is not None and database in ("mysql", "mariadb"):
        return _create_case_form(index, info.case_form[database], compiler)
    if info is not None:
        reason = refusal(info, str(index.name), database)
        if reason is not None:
            raise CompileError(reason)
    return compiler.visit_create_index(element, **kw)  # pyright: ignore[reportUnknownMemberType]


def _case_of(index: Index, where: str, compiler: DDLCompiler) -> tuple[str, str, str]:
    """The quoted table, the quoted index name and `CASE WHEN <where> THEN <column> END` of a one-column
    case-form index."""
    preparer = compiler.preparer
    assert index.table is not None  # an index Bast declared is always on its table
    (column,) = index.columns
    case = f"CASE WHEN {where} THEN {preparer.format_column(column)} END"
    return preparer.format_table(index.table), preparer.quote(str(index.name)), case


def _create_case_form(index: Index, where: str, compiler: DDLCompiler) -> str:
    table, name, case = _case_of(index, where, compiler)
    if not getattr(compiler.dialect, "is_mariadb", False):
        return f"CREATE UNIQUE INDEX {name} ON {table} (({case}))"
    (column,) = index.columns
    kind = compiler.dialect.type_compiler_instance.process(column.type)
    return f"ALTER TABLE {table} ADD COLUMN {name} {kind} AS ({case}) VIRTUAL INVISIBLE, ADD UNIQUE INDEX {name} ({name})"


@compiles(CreateIndex, "mariadb")
def _create_index_on_mariadb(element: CreateIndex, compiler: DDLCompiler, **kw: Any) -> str:
    """A MariaDB connection's dialect is named `mariadb` (a revision's compile uses MySQL's with `is_mariadb`): the
    case-form index gets its MariaDB form there too; any other index compiles as it always does there."""
    info = schema_object(element.element)
    if info is not None and info.case_form is not None:
        return _create_case_form(element.element, info.case_form["mariadb"], compiler)
    return compiler.visit_create_index(element, **kw)  # pyright: ignore[reportUnknownMemberType]


@compiles(DropIndex, "mariadb")
@compiles(DropIndex, "mysql")
def _drop_index(element: DropIndex, compiler: DDLCompiler, **kw: Any) -> str:
    """MariaDB: a case-form index drops its column with it, in one `ALTER TABLE`; any other drop as it always is."""
    index = element.element
    info = schema_object(index)
    if info is not None and info.case_form is not None and getattr(compiler.dialect, "is_mariadb", False):
        table, name, _ = _case_of(index, "", compiler)
        return f"ALTER TABLE {table} DROP INDEX {name}, DROP COLUMN {name}"
    return compiler.visit_drop_index(element, **kw)  # pyright: ignore[reportUnknownMemberType]


def add_table_schema(
    model: str,
    table: Table,
    schema: TableSchema,
    kept: Callable[[tuple[str, ...], str], tuple[str, ...]],
    *,
    tenant: bool,
    case_form: frozenset[str] = frozenset(),
) -> None:
    """Add `schema`'s indexes and checks to `table`, and its triggers to the table's create and drop.

    `kept` leaves out of a column list what the app's features drop (`organization_id` without the
    `organizations` feature on a model with an optional organization); on a tenant model `organization_id`
    is put first. The indexes named in `case_form` get MySQL's and MariaDB's CASE form (`SchemaObject.case_form`)."""
    _TABLES[table] = (model, schema)
    where = f"{model}.Meta.indexes"
    names: list[str] = []
    for declared in schema.indexes:
        fields = tuple(column.field if isinstance(column, Lower) else column for column in declared.columns)
        columns = kept(fields, "Meta.indexes")
        lowered = {column.field for column in declared.columns if isinstance(column, Lower)}
        expressions: list[Any] = [func.lower(table.c[name]) if name in lowered else table.c[name] for name in columns]
        tokens = [f"lower_{name}" if name in lowered else name for name in columns]
        if tenant:
            expressions.insert(0, table.c["organization_id"])
            tokens.insert(0, "organization_id")
        name = declared.name or f"{'uq' if declared.unique else 'ix'}_{table.name}_{'_'.join(tokens)}"
        check_name_length(where, name)
        if name in names:
            raise ConfigurationError(f"{where}: two indexes named {name}: give one a name")
        names.append(name)
        nullable = tuple(
            name for name in columns if name not in lowered and table.c[name].nullable
        ) if declared.unique else ()
        options: dict[str, Any] = {}
        label = f"{where}: {name}"
        if declared.where is not None:
            sql = sql_text(label, declared.where, "where")
            options["postgresql_where"] = PortableSQL(label, sql, database="postgresql")
            options["sqlite_where"] = PortableSQL(label, sql, database="sqlite")
            options["mssql_where"] = PortableSQL(label, sql, database="mssql", present=nullable)
        elif nullable:
            from bast.models.base import SqlServerPresent  # the same filter as a nullable unique field's

            options["mssql_where"] = SqlServerPresent(nullable)
        index = Index(name, *expressions, unique=declared.unique, **options)
        _OBJECTS[index] = SchemaObject(
            where,
            "index",
            unique=declared.unique,
            partial=declared.where is not None,
            expression=bool(lowered),
            case_form=(
                {database: sql[database] for database in ("mysql", "mariadb")}
                if name in case_form and declared.where is not None and (sql := sql_text(label, declared.where, "where"))
                else None
            ),
        )
    for check in schema.checks:
        name = f"ck_{table.name}_{check.name}"
        check_name_length(f"{model}.Meta.checks", name)
        label = f"{model}.Meta.checks: {name}"
        constraint = CheckConstraint(PortableSQL(label, sql_text(label, check.sql, "sql")), name=check.name)  # the convention: ck_<table>_<name>
        _OBJECTS[constraint] = SchemaObject(f"{model}.Meta.checks", "check")
        table.append_constraint(constraint)
    declared = {*names, *(f"ck_{table.name}_{check.name}" for check in schema.checks), *(t.name for t in schema.triggers)}
    for name in schema.external:
        if name in declared:
            raise ConfigurationError(f"{model}.Meta.external: {name} is declared in this Meta: an external name is made by hand")
    for trigger in schema.triggers:
        label = f"{model}.Meta.triggers: {trigger.name}"
        _on_create_and_drop(table, label, statements(label, trigger.create, "create"), statements(label, trigger.drop, "drop"))


def _on_create_and_drop(
    table: Table, label: str, create: dict[str, tuple[str, ...]], drop: dict[str, tuple[str, ...]]
) -> None:
    """Run `create` after `create_all` makes `table`, `drop` before it drops it (a PostgreSQL trigger's function
    outlives its table)."""

    def run(found: dict[str, tuple[str, ...]], connection: Connection) -> None:
        database = database_of(connection.dialect)
        sql = found.get(database)
        if sql is None:
            raise ConfigurationError(f"{label}: no SQL for {database} (it has SQL for {', '.join(found)})")
        for statement in sql:
            connection.exec_driver_sql(statement)

    def after_create(target: Table, connection: Connection, **_: Any) -> None:
        run(create, connection)

    def before_drop(target: Table, connection: Connection, **_: Any) -> None:
        run(drop, connection)

    event.listen(table, "after_create", after_create)
    event.listen(table, "before_drop", before_drop)
