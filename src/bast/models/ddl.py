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

from sqlalchemy import CheckConstraint, ColumnElement, Index, Table, event, func
from sqlalchemy.dialects import mssql
from sqlalchemy.engine import Connection, Dialect
from sqlalchemy.exc import CompileError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.schema import CreateIndex
from sqlalchemy.sql.compiler import DDLCompiler, SQLCompiler

from bast.errors import ConfigurationError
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


@dataclass(frozen=True, slots=True)
class SchemaObject:
    """What `schema_object` says about an index or check a model declared: where (`Product.Meta.indexes`), whether
    it is unique, partial or over an expression."""

    where: str
    kind: str  # "index" or "check"
    unique: bool = False
    partial: bool = False
    expression: bool = False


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


def _refusing(
    original: Callable[..., str],
) -> Callable[..., str]:
    def compile_create_index(element: CreateIndex, compiler: DDLCompiler, **kw: Any) -> str:
        index = element.element
        info = schema_object(index)
        if info is not None:
            reason = refusal(info, str(index.name), database_of(compiler.dialect))
            if reason is not None:
                raise CompileError(reason)
        return original(element, compiler, **kw)

    return compile_create_index


compiles(CreateIndex, "mysql")(_refusing(lambda element, compiler, **kw: compiler.visit_create_index(element, **kw)))
compiles(CreateIndex, "mssql")(_refusing(lambda element, compiler, **kw: compiler.visit_create_index(element, **kw)))


def add_table_schema(model: str, table: Table, schema: TableSchema, kept: Callable[[tuple[str, ...], str], tuple[str, ...]], *, tenant: bool) -> None:
    """Add `schema`'s indexes and checks to `table`, and its triggers to the table's create and drop.

    `kept` leaves out of a column list what the app's features drop (`organization_id` without the
    `organizations` feature on a model with an optional organization); on a tenant model `organization_id`
    is put first."""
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
            where, "index", unique=declared.unique, partial=declared.where is not None, expression=bool(lowered)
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

    event.listen(table, "after_create", lambda target, connection, **_: run(create, connection))  # pyright: ignore[reportUnknownLambdaType]
    event.listen(table, "before_drop", lambda target, connection, **_: run(drop, connection))  # pyright: ignore[reportUnknownLambdaType]
