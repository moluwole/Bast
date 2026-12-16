"""Alembic hooks shared by the migration environment and `organizations:backfill`.

`render_item` writes Bast's column types as plain SQLAlchemy ones, so migrations do not depend on
Bast internals, and the timestamps' UTC server default as a per-dialect lookup the migration resolves
when it runs (a revision written against SQLite or PostgreSQL still gives UTC with microseconds on
MySQL, MariaDB and SQL Server). `compare_type` stops autogenerate reporting the same column as changed just because
a database reflects it under another name (MySQL's `TINYINT(1)` for a boolean, `LONGTEXT` for text).
"""

import re
import sys
import warnings
from collections.abc import Callable
from typing import Any, Final, Literal, cast

from alembic.autogenerate import renderers
from alembic.autogenerate.compare import comparators
from alembic.operations import ops as alembic_ops
from alembic.util import DispatchPriority, PriorityDispatchResult
from sqlalchemy import Boolean, CheckConstraint, DateTime, DefaultClause, Index, Table, Text, event, text, types
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import CompileError
from sqlalchemy.schema import AddConstraint, CreateIndex, DropConstraint, DropIndex
from sqlalchemy.dialects import mssql, mysql, oracle, postgresql, sqlite
from sqlalchemy.engine import Connection, Dialect

from bast.database.dialect import _ddl_warning as ddl_warning  # pyright: ignore[reportPrivateUsage]
from bast.models.ddl import schema_object, table_schema_of
from bast.models.table_schema import Trigger, statements
from bast.models.fields import MSSQL_EXACT_COLLATION, MYSQL_COLLATION, UUID_TEXT_LENGTH, PortableUUID, UTCDateTime, server_utc_now

_UTC_DATETIME_CODE = (
    'sa.DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")'
    '.with_variant(mssql.DATETIME2(precision=6), "mssql")'
    '.with_variant(oracle.TIMESTAMP(timezone=True), "oracle")'
)
_UTC_DATETIME_IMPORTS = (
    "from sqlalchemy.dialects import mssql",
    "from sqlalchemy.dialects import mysql",
    "from sqlalchemy.dialects import oracle",
)
_UUID_CODE = (
    f"sa.String({UUID_TEXT_LENGTH}).with_variant(postgresql.UUID(as_uuid=True), 'postgresql')"
    f".with_variant(mysql.VARCHAR({UUID_TEXT_LENGTH}, charset='utf8mb4', collation={MYSQL_COLLATION!r}), 'mysql', 'mariadb')"
    f".with_variant(mssql.NVARCHAR({UUID_TEXT_LENGTH}, collation={MSSQL_EXACT_COLLATION!r}), 'mssql')"
)
_UUID_IMPORTS = (
    "from sqlalchemy.dialects import mssql",
    "from sqlalchemy.dialects import mysql",
    "from sqlalchemy.dialects import postgresql",
)


_UTC_NOW_DIALECTS: tuple[tuple[str, Dialect], ...] = (
    ("postgresql", postgresql.dialect()),
    ("sqlite", sqlite.dialect()),
    ("mysql", mysql.dialect()),
    ("mariadb", mysql.dialect(is_mariadb=True)),
    ("mssql", mssql.dialect()),
    ("oracle", oracle.dialect()),
)


def utc_now_sql() -> dict[str, str]:
    """`server_utc_now()` as each known dialect writes it: the lookup a migration resolves by the live
    dialect when it runs (the timestamps' server default, here and in `organizations:backfill`)."""
    return {name: str(server_utc_now().compile(dialect=dialect)) for name, dialect in _UTC_NOW_DIALECTS}


def render_utc_now() -> str:
    """The code a migration holds for the timestamps' server default: the `utc_now_sql()` lookup, resolved
    when the migration runs by the live dialect (standard SQL for any other), never the SQL of the
    database the migration happened to be written against."""
    return f"sa.text({utc_now_sql()!r}.get(op.get_bind().dialect.name, 'CURRENT_TIMESTAMP'))"


def is_utc_now_default(obj: Any) -> bool:
    """Whether `obj` (a column's server default) is Bast's `server_utc_now()`."""
    return isinstance(obj, DefaultClause) and isinstance(obj.arg, server_utc_now)


def render_item(type_: str, obj: Any, autogen_context: Any) -> str | Literal[False]:
    """`UTCDateTime` as `DateTime(timezone=True)` plus its MySQL/MariaDB, SQL Server and Oracle variants; `PortableUUID`
    as a 36-character string with its PostgreSQL `uuid` and exact-collation variants;
    the UTC timestamp server default as `render_utc_now()`."""
    if type_ == "type" and isinstance(obj, UTCDateTime):
        autogen_context.imports.update(_UTC_DATETIME_IMPORTS)
        return _UTC_DATETIME_CODE
    if type_ == "type" and isinstance(obj, PortableUUID):
        autogen_context.imports.update(_UUID_IMPORTS)
        return _UUID_CODE
    if type_ == "server_default" and is_utc_now_default(obj):
        return render_utc_now()
    return False


def compare_type(
    context: Any, inspected_column: Any, metadata_column: Any, inspected_type: Any, metadata_type: Any
) -> bool | None:
    """`False` when the database's type is a known equivalent of the model's, `None` to let Alembic decide.

    `True` only for a datetime that is known to have lost microseconds or the time zone (a SQL Server
    DATETIME2's precision is not reflected, so that one is never reported); every other real difference
    (a changed length, an integer where text belongs) is left to Alembic's own comparison.
    """
    if isinstance(metadata_type, Boolean) and _is_boolean_storage(inspected_type):
        return False
    if _is_unbounded_text(metadata_type) and _is_unbounded_text(inspected_type):
        return False
    if isinstance(metadata_type, UTCDateTime):
        return _datetime_verdict(inspected_type, _dialect_name(context))
    if isinstance(metadata_type, PortableUUID):
        return _uuid_verdict(inspected_type)
    return None


def _uuid_verdict(reflected: Any) -> bool | None:
    """`PortableUUID` against a reflected column: `False` for a native `uuid` or a 36-character string (how it
    is stored), `None` for SQL Server's UNIQUEIDENTIFIER (Alembic decides), `True` for anything else."""
    if isinstance(reflected, types.Uuid | postgresql.UUID):
        return None if isinstance(reflected, mssql.UNIQUEIDENTIFIER) else False
    if isinstance(reflected, types.String) and not isinstance(reflected, Text):
        return reflected.length != UUID_TEXT_LENGTH
    return True


def _dialect_name(context: Any) -> str | None:
    dialect = getattr(context, "dialect", None)
    return getattr(dialect, "name", None)


def _is_boolean_storage(reflected: Any) -> bool:
    if isinstance(reflected, mysql.TINYINT):
        return reflected.display_width == 1
    return isinstance(reflected, mssql.BIT | types.Boolean)


def _is_unbounded_text(reflected: Any) -> bool:
    """`Text`, its dialect spellings (`LONGTEXT`, `CLOB`, ...) and a `VARCHAR`/`NVARCHAR` with no length (`max`)."""
    if isinstance(reflected, Text | types.CLOB | types.TEXT):
        return True
    return isinstance(reflected, types.String) and reflected.length is None


def _datetime_verdict(reflected: Any, dialect_name: str | None) -> bool | None:
    """`UTCDateTime` against a reflected datetime: `False` when equivalent, `True` when the column
    would lose microseconds or the time zone, `None` when it is no datetime at all."""
    if not isinstance(reflected, DateTime):
        return None
    if isinstance(reflected, mysql.DATETIME):
        return reflected.fsp != 6
    if isinstance(reflected, mssql.DATETIME2):
        precision = cast(int | None, reflected.precision)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        # SQLAlchemy's SQL Server reflection never passes a DATETIME2 precision (it is None), so a
        # lower precision cannot be detected there; an explicit one (as in tests) is compared.
        return precision is not None and precision < 6
    if isinstance(reflected, mysql.TIMESTAMP | mssql.DATETIMEOFFSET | mssql.SMALLDATETIME | oracle.DATE):
        return True
    if dialect_name == "mssql":
        return True  # a plain SQL Server DATETIME rounds to 3 ms
    if dialect_name in ("postgresql", "oracle") or isinstance(reflected, postgresql.TIMESTAMP | oracle.TIMESTAMP):
        return not reflected.timezone  # these reflect the time zone: without it a real change
    return False


def warn_before_ddl(migration_context: Any) -> None:
    """Make the configured Alembic `MigrationContext` warn before it applies anything to a database whose
    DDL is not transactional (MySQL, MariaDB, Oracle): when the plan of the run holds at least one revision,
    `ddl_warning` for the live dialect is printed to stderr first, once per run. Autogenerate plans none,
    so it prints nothing. The migration environment calls it right after `context.configure(...)`.

    It wraps the context's step planner (`_migrations_fn`, which `run_migrations` calls once): Alembic has
    no public hook that runs before the first step. If a later Alembic no longer has it, the warning is
    printed at once, whether or not a revision then runs."""
    warning = ddl_warning(migration_context.dialect.name)
    if warning is None:
        return
    if not hasattr(migration_context, "_migrations_fn"):
        print(warning, file=sys.stderr, flush=True)
        return
    steps: Any = getattr(migration_context, "_migrations_fn")
    if steps is None:
        return

    def planned(heads: Any, context: Any) -> list[Any]:
        revisions = list(steps(heads, context))
        if revisions:
            print(warning, file=sys.stderr, flush=True)
        return revisions

    migration_context._migrations_fn = planned  # noqa: SLF001


def drop_tables_whole(script: Any) -> None:
    """Remove a revision's `drop_index` operations on tables the same revision drops.

    Alembic writes them before each `drop_table` (the reverse of creating a table, then its indexes).
    Dropping the table drops its indexes on every database, and MySQL and MariaDB refuse to drop an
    index a foreign key still needs (error 1553), so an initial migration could not be rolled back there.
    `script` is the `MigrationScript` Alembic hands `process_revision_directives`; it is changed in place.

    It also runs `key_app_wide_ai_limits`, Bast's other rewrite of a revision: every project's `env.py` calls this
    function (it is written once, from the template, and never overwritten), so a step added here reaches the
    projects that exist already.
    """
    for container in (*script.upgrade_ops_list, *script.downgrade_ops_list):
        container.ops = _without_index_drops_of_dropped_tables(container.ops)
    key_app_wide_ai_limits(script)


_AI_LIMITS = "bast_ai_limits"
_AI_LIMITS_KEY = "organization_id"
_AI_LIMITS_UNIQUE = f"uq_{_AI_LIMITS}_{_AI_LIMITS_KEY}"
"""The key's name, before and after: a unique index while the column was nullable (`_unique_key`), a unique
constraint now."""

_MERGE_APP_WIDE_AI_LIMITS = (
    # MySQL and MariaDB refuse a subquery on the table a DELETE deletes from (error 1093) unless it is wrapped in
    # a derived table, which every database reads. 0 is `bast.ai.usage_store.NO_ORGANIZATION`, written as a
    # literal: a revision imports nothing from Bast.
    #
    # A row keyed 0 already (written by this Bast before the revision ran) is the limit in force: the NULL rows go.
    f"DELETE FROM {_AI_LIMITS} WHERE {_AI_LIMITS_KEY} IS NULL AND EXISTS "
    f"(SELECT 1 FROM (SELECT id FROM {_AI_LIMITS} WHERE {_AI_LIMITS_KEY} = 0) keyed)",
    # Otherwise the lowest-id NULL row is: the one the old code read and updated (`first()` orders by id), the
    # others being the extra inserts of a race, never read again.
    f"DELETE FROM {_AI_LIMITS} WHERE {_AI_LIMITS_KEY} IS NULL AND id <> "
    f"(SELECT oldest FROM (SELECT MIN(id) AS oldest FROM {_AI_LIMITS} WHERE {_AI_LIMITS_KEY} IS NULL) app_wide)",
    f"UPDATE {_AI_LIMITS} SET {_AI_LIMITS_KEY} = 0 WHERE {_AI_LIMITS_KEY} IS NULL",
)
_UNKEY_APP_WIDE_AI_LIMIT = f"UPDATE {_AI_LIMITS} SET {_AI_LIMITS_KEY} = NULL WHERE {_AI_LIMITS_KEY} = 0"


def key_app_wide_ai_limits(script: Any) -> None:
    """Merge the app-wide `bast_ai_limits` rows into one keyed 0, in a revision that makes the key NOT NULL.

    The `ai` feature's limits table keyed its app-wide row (the calls made with no organization) by a NULL
    `organization_id` at first, and a unique key lets any number of NULL rows in, so concurrent first limits
    could each insert one (ticket 17tnw2btr1c). The key is now `NO_ORGANIZATION`, 0, NOT NULL, and a unique
    constraint instead of a unique index. Autogenerate writes the column's change for a database that has the
    old table, but not its data, and not the key's on every database (SQL Server's reflection does not report
    it, and then refuses to alter a column the old index is on: error 5074). So in that revision's operations on
    the table, this writes the key's change itself, around the column's:

    - upgrade: the statements that keep one app-wide row and key it 0 (the row keyed 0 if one is there already,
      else the lowest-id NULL row: the limit in force), then the old index dropped, the column made NOT NULL,
      the unique constraint created;
    - downgrade: the constraint dropped, the column made nullable, the old index created again (filtered on SQL
      Server to the rows with a key, as `_unique_key` made it), then the row given its NULL key back.

    Any other revision is left alone. It is not idempotent (a second run writes the data step twice), so it has
    one caller, `drop_tables_whole`. `script` is the `MigrationScript` Alembic hands
    `process_revision_directives`; it is changed in place.
    """
    for container in script.upgrade_ops_list:
        container.ops = _around_key_change(container.ops, nullable=False)
    for container in script.downgrade_ops_list:
        container.ops = _around_key_change(container.ops, nullable=True)


def _around_key_change(operations: list[Any], *, nullable: bool) -> list[Any]:
    kept: list[Any] = []
    for op in operations:
        if not _changes_ai_limits_key(op, nullable=nullable):
            kept.append(op)
            continue
        rest = [inner for inner in op.ops if not _is_ai_limits_unique(inner)]
        if nullable:
            op.ops = [
                alembic_ops.DropConstraintOp(_AI_LIMITS_UNIQUE, _AI_LIMITS, type_="unique"),
                *rest,
                alembic_ops.CreateIndexOp(
                    _AI_LIMITS_UNIQUE,
                    _AI_LIMITS,
                    [_AI_LIMITS_KEY],
                    unique=True,
                    mssql_where=text(f"[{_AI_LIMITS_KEY}] IS NOT NULL"),
                ),
            ]
            kept.extend([op, alembic_ops.ExecuteSQLOp(_UNKEY_APP_WIDE_AI_LIMIT)])
        else:
            op.ops = [
                alembic_ops.DropIndexOp(_AI_LIMITS_UNIQUE, _AI_LIMITS),
                *rest,
                alembic_ops.CreateUniqueConstraintOp(_AI_LIMITS_UNIQUE, _AI_LIMITS, [_AI_LIMITS_KEY]),
            ]
            kept.extend([*(alembic_ops.ExecuteSQLOp(sql) for sql in _MERGE_APP_WIDE_AI_LIMITS), op])
    return kept


def _is_ai_limits_unique(op: Any) -> bool:
    """Whether `op` creates or drops the key, as autogenerate writes it on some databases (written again here)."""
    kinds = (
        alembic_ops.DropIndexOp,
        alembic_ops.CreateIndexOp,
        alembic_ops.DropConstraintOp,
        alembic_ops.AddConstraintOp,
    )
    return isinstance(op, kinds) and str(getattr(op, "index_name", None) or getattr(op, "constraint_name", None)) == (
        _AI_LIMITS_UNIQUE
    )


def _changes_ai_limits_key(op: Any, *, nullable: bool) -> bool:
    return (
        isinstance(op, alembic_ops.ModifyTableOps)
        and op.table_name == _AI_LIMITS
        and any(
            isinstance(inner, alembic_ops.AlterColumnOp)
            and inner.column_name == _AI_LIMITS_KEY
            and inner.modify_nullable is nullable
            for inner in op.ops
        )
    )


def _without_index_drops_of_dropped_tables(operations: list[Any]) -> list[Any]:
    dropped = {
        (op.schema, op.table_name) for op in operations if isinstance(op, alembic_ops.DropTableOp)
    }
    kept: list[Any] = []
    for op in operations:
        if isinstance(op, alembic_ops.ModifyTableOps) and (op.schema, op.table_name) in dropped:
            op.ops = [inner for inner in op.ops if not isinstance(inner, alembic_ops.DropIndexOp)]
            if not op.ops:
                continue
        kept.append(op)
    return kept


_BATCH_TEMP_PREFIX = "_alembic_tmp_"
_BATCH_TEMP_NAME_LENGTH = 50  # Alembic's `_calc_temp_name`: ("_alembic_tmp_%s" % name)[0:50]
_BATCH_ORIGINAL_KEY = "bast_batch_original"  # `Table.info` key: the name of the table being rebuilt

# SQLite's column constraint: PRIMARY KEY [ASC | DESC] [ON CONFLICT <resolution>] AUTOINCREMENT. Other forms
# SQLite accepts (a comment between the words, `PRIMARY KEY (id AUTOINCREMENT)`) are not carried over: the
# bare word is looked for too, to say so.
_AUTOINCREMENT = re.compile(
    r"\bPRIMARY\s+KEY(?:\s+(?:ASC|DESC))?(?:\s+ON\s+CONFLICT\s+\w+)?\s+AUTOINCREMENT\b", re.IGNORECASE
)
_AUTOINCREMENT_WORD = re.compile(r"\bAUTOINCREMENT\b", re.IGNORECASE)
_NOT_CARRIED = (
    "AUTOINCREMENT and the id counter were not carried over, so the rebuilt table may hand out a deleted "
    "row's id again (see UPGRADE.md for how to rebuild it with AUTOINCREMENT)."
)


def _warn(message: str) -> None:
    """Print a rebuild warning to stderr, as `warn_before_ddl` does: an app's logging set-up cannot hide it."""
    print(f"Warning: SQLite batch rebuild: {message}", file=sys.stderr, flush=True)


def _sqlite_schema(connection: Connection, schema: str | None) -> str:
    """The prefix that names `schema`'s own catalog tables (`"aux".`), or none for the main database."""
    return "" if schema is None else connection.dialect.identifier_preparer.quote_identifier(schema) + "."


def _batch_original(connection: Connection, temp: Table) -> tuple[str, str] | None:
    """The name and `CREATE TABLE` SQL of the table Alembic's batch mode is rebuilding as `temp`.

    Alembic names the temp table `_alembic_tmp_<name>` cut to 50 characters. A shorter temp name is
    matched exactly. A 50-character one may have been cut, so every table whose name starts with what is
    left of it is a candidate, and one is taken only if it is the only one. Otherwise `None`, with a
    warning: the rebuilt table then gets neither `AUTOINCREMENT` nor the counter.
    """
    suffix = temp.name[len(_BATCH_TEMP_PREFIX) :]
    catalog = _sqlite_schema(connection, temp.schema) + "sqlite_master"
    rows = connection.execute(text(f"SELECT name, sql FROM {catalog} WHERE type = 'table'")).all()  # noqa: S608
    if len(temp.name) < _BATCH_TEMP_NAME_LENGTH:
        candidates = [(name, sql) for name, sql in rows if name == suffix]
    else:
        candidates = [(name, sql) for name, sql in rows if name.startswith(suffix) and name != temp.name]
    if len(candidates) == 1:
        return candidates[0]
    where = "" if temp.schema is None else f" in schema {temp.schema!r}"
    if candidates:
        names = ", ".join(repr(name) for name, _ in candidates)
        _warn(f"could not tell which table{where} is being rebuilt as {temp.name!r} (one of {names}); {_NOT_CARRIED}")
    elif len(temp.name) < _BATCH_TEMP_NAME_LENGTH:
        _warn(f"no table {suffix!r}{where} found for {temp.name!r}; {_NOT_CARRIED}")
    else:
        _warn(f"no table{where} whose name starts with {suffix!r} found for {temp.name!r}; {_NOT_CARRIED}")
    return None


@event.listens_for(Table, "before_create")
def keep_sqlite_autoincrement(target: Table, connection: Connection, **_: Any) -> None:
    """Make Alembic's SQLite batch rebuild keep `AUTOINCREMENT` on the table it rebuilds.

    Batch mode builds `_alembic_tmp_<name>` from reflection, and SQLAlchemy does not reflect
    `AUTOINCREMENT`, so the rebuilt table would lose it and SQLite would start handing out a deleted
    row's id again (a revoked API key's id must never go to a later key). Before that temp table is
    created, look the original up in its schema's `sqlite_master` and, if its primary key was
    `AUTOINCREMENT`, say so on the temp table (and remember the original's name for
    `keep_sqlite_id_counter`). A table without the keyword is left without it.

    It lives in this module because `env.py` (the template and every existing project's) imports it, so
    registering it at import is what makes it active in every project's migrations.
    """
    if connection.dialect.name != "sqlite" or not target.name.startswith(_BATCH_TEMP_PREFIX):
        return
    original = _batch_original(connection, target)
    if original is None:
        return
    name, sql = original[0], original[1] or ""
    if _AUTOINCREMENT.search(sql):
        target.dialect_options["sqlite"]["autoincrement"] = True
        target.info[_BATCH_ORIGINAL_KEY] = name
    elif _AUTOINCREMENT_WORD.search(sql):
        _warn(f"table {name!r} says AUTOINCREMENT in a form Bast does not recognise; {_NOT_CARRIED}")


@event.listens_for(Table, "after_create")
def keep_sqlite_id_counter(target: Table, connection: Connection, **_: Any) -> None:
    """Carry the rebuilt table's id counter (its `sqlite_sequence` row) over to Alembic's temp table.

    The temp table's counter would otherwise start at the highest id of the rows copied into it, so the
    ids of rows deleted from the top of the table before the rebuild would be handed out again. SQLite
    keeps `seq` at the larger of its value and every id inserted, so the copy of the rows cannot lower it;
    dropping the original deletes its row, and renaming the temp table renames the temp table's row.
    """
    original = target.info.pop(_BATCH_ORIGINAL_KEY, None)
    if original is None or connection.dialect.name != "sqlite":
        return
    schema = _sqlite_schema(connection, target.schema)
    has_sequence = connection.execute(
        text(f"SELECT count(*) FROM {schema}sqlite_master WHERE name = 'sqlite_sequence'")  # noqa: S608
    ).scalar()
    if not has_sequence:
        return  # the temp table did not get AUTOINCREMENT (only an integer primary key can), so no counter
    sequence = schema + "sqlite_sequence"
    connection.execute(
        text(f"INSERT INTO {sequence} (name, seq) SELECT :temp, seq FROM {sequence} WHERE name = :original"),  # noqa: S608
        {"temp": target.name, "original": original},
    )


# --- A model's table-level schema in autogenerate (`Meta.indexes`, `checks`, `triggers`, `external`) ---------------

_SCHEMA_DIALECTS: Final = {
    "postgresql": postgresql.dialect(),
    "sqlite": sqlite.dialect(),
    "mysql": mysql.dialect(),
    "mariadb": mysql.dialect(is_mariadb=True),
    "mssql": mssql.dialect(),
}
_DATABASE_CODE: Final = (
    "bast_database = 'mariadb' if getattr(op.get_bind().dialect, 'is_mariadb', False) else op.get_bind().dialect.name"
)


class SchemaObjectOp(alembic_ops.MigrateOperation):
    """Create or drop one index, check or trigger a model declares, written for every database: `sql` holds each
    database's statements, `refused` why a database cannot have it. On SQLite a check is added or dropped by a batch
    rebuild (`sqlite_check`: `("add", sql)` or `("drop", None)`), which keeps the table's other indexes and triggers.

    Rendered as code that picks the live database's statements when the revision runs, so a revision written
    against one database runs on another; on a database it refuses it stops with the reason. `reverse` is the
    downgrade."""

    def __init__(
        self,
        table: str,
        kind: str,
        name: str,
        action: str,
        sql: dict[str, tuple[str, ...]],
        refused: dict[str, str],
        reverse: "SchemaObjectOp | None" = None,
        sqlite_check: tuple[str, str | None] | None = None,
    ) -> None:
        self.table = table
        self.kind = kind
        self.name = name
        self.action = action
        self.sql = sql
        self.refused = refused
        self._reverse = reverse
        self.sqlite_check = sqlite_check

    def pair(self, other: "SchemaObjectOp") -> None:
        """Make `other` this operation's reverse, and this one `other`'s."""
        self._reverse, other._reverse = other, self

    def reverse(self) -> "SchemaObjectOp":
        if self._reverse is None:
            raise NotImplementedError(f"{self.action} {self.kind} {self.name} has no reverse")
        return self._reverse

    def to_diff_tuple(self) -> tuple[Any, ...]:
        return (f"{self.action}_{self.kind}", self.table, self.name)


def _paired(upgrade: SchemaObjectOp, downgrade: SchemaObjectOp) -> SchemaObjectOp:
    upgrade.pair(downgrade)
    return upgrade


def _compiled(where: str, compile_for: "Callable[[Dialect], Any]") -> tuple[dict[str, tuple[str, ...]], dict[str, str]]:
    """Each database's statements from `compile_for(dialect)`, or why it refuses them (a `CompileError`)."""
    sql: dict[str, tuple[str, ...]] = {}
    refused: dict[str, str] = {}
    for database, dialect in _SCHEMA_DIALECTS.items():
        try:
            sql[database] = (str(compile_for(dialect)).strip(),)
        except CompileError as exc:
            refused[database] = str(exc.args[0]) if exc.args else f"{where}: refused on {database}"
    return sql, refused


def _index_ops(table: Table, index: Index) -> SchemaObjectOp:
    where = f"{table.name}.{index.name}"
    create, refused = _compiled(where, lambda dialect: CreateIndex(index).compile(dialect=dialect))
    drop = {database: (str(DropIndex(index).compile(dialect=_SCHEMA_DIALECTS[database])).strip(),) for database in create}
    name = str(index.name)
    return _paired(
        SchemaObjectOp(table.name, "index", name, "create", create, refused),
        SchemaObjectOp(table.name, "index", name, "drop", drop, refused),
    )


def _check_ops(table: Table, check: CheckConstraint) -> SchemaObjectOp:
    where = f"{table.name}.{check.name}"
    add, refused = _compiled(where, lambda dialect: AddConstraint(check).compile(dialect=dialect))
    drop = {database: (str(DropConstraint(check).compile(dialect=_SCHEMA_DIALECTS[database])).strip(),) for database in add}
    name = str(check.name)
    sqlite = None
    if "sqlite" in add:
        sqlite = str(check.sqltext.compile(dialect=_SCHEMA_DIALECTS["sqlite"]))
        del add["sqlite"], drop["sqlite"]
    return _paired(
        SchemaObjectOp(table.name, "check", name, "add", add, refused, sqlite_check=None if sqlite is None else ("add", sqlite)),
        SchemaObjectOp(table.name, "check", name, "drop", drop, refused, sqlite_check=None if sqlite is None else ("drop", None)),
    )


def _written_against(table_name: str, name: str, database: str) -> dict[str, str]:
    return {
        other: f"{table_name}.{name}: the downgrade puts back what {database} had, so it runs on {database} only"
        for other in _SCHEMA_DIALECTS
        if other != database
    }


def _reflected_check_drop(table_name: str, database: str, name: str, sqltext: str) -> SchemaObjectOp:
    """Drop a `ck_<table>_*` check the models no longer declare, on every database. The downgrade adds it back as
    this database reflects it, so it runs on this database only."""
    drop: dict[str, tuple[str, ...]] = {}
    for other, dialect in _SCHEMA_DIALECTS.items():
        if other == "sqlite":
            continue
        quoted = dialect.identifier_preparer
        drop_word = "CHECK" if other == "mysql" else "CONSTRAINT"
        drop[other] = (f"ALTER TABLE {quoted.quote(table_name)} DROP {drop_word} {quoted.quote(name)}",)
    refused = _written_against(table_name, name, database)
    if database == "sqlite":
        add: dict[str, tuple[str, ...]] = {}
        sqlite_add: tuple[str, str | None] | None = ("add", sqltext)
    else:
        quoted = _SCHEMA_DIALECTS[database].identifier_preparer
        table_sql, name_sql = quoted.quote(table_name), quoted.quote(name)
        add = {database: (f"ALTER TABLE {table_sql} ADD CONSTRAINT {name_sql} CHECK ({sqltext})",)}
        sqlite_add = None
    return _paired(
        SchemaObjectOp(table_name, "check", name, "drop", drop, {}, sqlite_check=("drop", None)),
        SchemaObjectOp(table_name, "check", name, "add", add, refused, sqlite_check=sqlite_add),
    )


def _reflected_index_drop(table_name: str, database: str, name: str, create_sql: str) -> SchemaObjectOp:
    """Drop an expression index the models no longer declare, which Alembic cannot read on SQLite and MySQL and so
    would never drop, on every database. The downgrade re-creates it as this database has it, on this database
    only."""
    drop: dict[str, tuple[str, ...]] = {}
    for other, dialect in _SCHEMA_DIALECTS.items():
        quoted = dialect.identifier_preparer
        on = f" ON {quoted.quote(table_name)}" if other in ("mysql", "mariadb", "mssql") else ""
        drop[other] = (f"DROP INDEX {quoted.quote(name)}{on}",)
    return _paired(
        SchemaObjectOp(table_name, "index", name, "drop", drop, {}),
        SchemaObjectOp(
            table_name, "index", name, "create", {database: (create_sql,)}, _written_against(table_name, name, database)
        ),
    )


_MYSQL_INDEX_PARTS: Final = (
    "SELECT INDEX_NAME, NON_UNIQUE, COLUMN_NAME, EXPRESSION, SUB_PART, COLLATION FROM information_schema.STATISTICS "
    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table ORDER BY INDEX_NAME, SEQ_IN_INDEX"
)
_SQLITE_INDEX_SQL: Final = "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = :table AND sql IS NOT NULL"
_BAST_INDEX_PREFIXES: Final = ("uq_", "ix_")


def _unread_indexes(connection: Connection, inspector: Any, table: str) -> dict[str, str]:
    """The table's indexes named like Bast's (`uq_`, `ix_`) that Alembic cannot read (expression indexes on SQLite
    and MySQL, not MariaDB), each with the statement that creates it as the database has it."""
    name = connection.dialect.name
    if name not in ("sqlite", "mysql") or getattr(connection.dialect, "is_mariadb", False):
        return {}  # Alembic reads every index the other databases have (MariaDB has no expression indexes)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        seen = {str(i["name"]) for i in inspector.get_indexes(table)}
        seen |= {str(u["name"]) for u in inspector.get_unique_constraints(table) if u.get("name")}
    found: dict[str, str] = {}
    if name == "sqlite":
        for index_name, sql in connection.execute(text(_SQLITE_INDEX_SQL), {"table": table}):
            found[str(index_name)] = str(sql)
    else:
        rows = connection.execute(text(_MYSQL_INDEX_PARTS), {"table": table}).all()
        found = _mysql_index_statements(rows, table, connection.dialect.identifier_preparer)
    return {
        index_name: sql
        for index_name, sql in found.items()
        if index_name not in seen and index_name.startswith(_BAST_INDEX_PREFIXES)
    }


def _mysql_index_statements(rows: Any, table: str, quoted: Any) -> dict[str, str]:
    """Each index's `CREATE INDEX`, from its `information_schema.STATISTICS` rows (`_MYSQL_INDEX_PARTS`, in key
    order): a column with its prefix length and order, or an expression."""
    parts: dict[str, tuple[bool, list[str]]] = {}
    for index_name, non_unique, column, expression, sub_part, collation in rows:
        _, columns = parts.setdefault(str(index_name), (not int(non_unique), []))
        part = f"({expression})" if column is None else quoted.quote(str(column))
        if column is not None and sub_part is not None:
            part += f"({int(sub_part)})"  # a prefix of the column
        columns.append(part + (" DESC" if collation == "D" else ""))
    return {
        index_name: (
            f"CREATE {'UNIQUE ' if unique else ''}INDEX {quoted.quote(index_name)} "
            f"ON {quoted.quote(table)} ({', '.join(columns)})"
        )
        for index_name, (unique, columns) in parts.items()
    }


class SqliteKeepOp(alembic_ops.MigrateOperation):
    """On SQLite, around Alembic's own changes to a model's table: `save` notes the table's indexes and triggers,
    `restore` re-creates those an Alembic batch rebuild lost (expression indexes and triggers), except the ones
    `skip` names (those this direction's change drops: on upgrade what Alembic's change drops, on downgrade what
    it creates, `reverse_skip`). A no-op on other databases. `reverse` swaps the two phases and the two skip lists,
    so the downgrade is kept the same way."""

    def __init__(self, table: str, phase: str, skip: tuple[str, ...] = (), reverse_skip: tuple[str, ...] = ()) -> None:
        self.table = table
        self.phase = phase
        self.skip = skip
        self.reverse_skip = reverse_skip

    def reverse(self) -> "SqliteKeepOp":
        return SqliteKeepOp(self.table, "restore" if self.phase == "save" else "save", self.reverse_skip, self.skip)

    def to_diff_tuple(self) -> tuple[Any, ...]:
        return (f"sqlite_{self.phase}", self.table)


@renderers.dispatch_for(SqliteKeepOp)
def _render_sqlite_keep(autogen_context: Any, op: SqliteKeepOp) -> list[str]:
    variable = "bast_kept_" + re.sub(r"\W", "_", op.table)
    comment = f"Bast: on SQLite, {op.phase} the indexes and triggers of {op.table}".encode("unicode_escape").decode("ascii")
    lines = [f"# {comment}", "if op.get_bind().dialect.name == 'sqlite':"]
    if op.phase == "save":
        lines.append(f"{variable} = op.get_bind().exec_driver_sql({_SQLITE_KEPT!r}, ({op.table!r},)).all()")
    else:
        lines.append(
            "bast_present = {row[0] for row in op.get_bind().exec_driver_sql("
            f"{_SQLITE_NAMES!r}, ({op.table!r},)).all()}}"
        )
        lines.append(f"for bast_name, bast_statement in {variable}:")
        lines.append(f"if bast_name not in bast_present and bast_name not in {op.skip!r}:")
        lines.append("op.get_bind().exec_driver_sql(bast_statement)")
        lines.append("")
        lines.append("")
    lines.append("")
    return lines


def _alembic_drops(op: Any) -> set[str]:
    return {
        str(name)
        for inner in op.ops
        if isinstance(inner, (alembic_ops.DropIndexOp, alembic_ops.DropConstraintOp))
        and (name := _op_name(inner)) is not None
    }


def _alembic_creates(op: Any) -> set[str]:
    return {
        str(name)
        for inner in op.ops
        if isinstance(inner, (alembic_ops.CreateIndexOp, alembic_ops.AddConstraintOp))
        and (name := _op_name(inner)) is not None
    }


def _keep_sqlite_objects(operations: list[Any], tables: set[str]) -> list[Any]:
    """`operations` with each Alembic change to one of `tables` wrapped in a `SqliteKeepOp` save and restore."""
    kept: list[Any] = []
    for op in operations:
        if isinstance(op, alembic_ops.ModifyTableOps) and op.table_name in tables and op.schema is None:
            drops, creates = tuple(sorted(_alembic_drops(op))), tuple(sorted(_alembic_creates(op)))
            kept.extend(
                [
                    SqliteKeepOp(op.table_name, "save", drops, creates),
                    op,
                    SqliteKeepOp(op.table_name, "restore", drops, creates),
                ]
            )
        else:
            kept.append(op)
    return kept


def _trigger_ops(model: str, table: Table, trigger: Trigger) -> SchemaObjectOp:
    label = f"{model}.Meta.triggers: {trigger.name}"
    create = statements(label, trigger.create, "create")
    drop = statements(label, trigger.drop, "drop")
    refused = {
        database: f"{label}: no SQL for {database} (it has SQL for {', '.join(create)})"
        for database in _SCHEMA_DIALECTS
        if database not in create
    }
    return _paired(
        SchemaObjectOp(table.name, "trigger", trigger.name, "create", create, refused),
        SchemaObjectOp(table.name, "trigger", trigger.name, "drop", drop, refused),
    )


@renderers.dispatch_for(SchemaObjectOp)
def _render_schema_object(autogen_context: Any, op: SchemaObjectOp) -> list[str]:
    """The revision's code for `op`: the live database's statements, run as written (no bind parameters), or the
    reason it refuses them."""
    known: set[str] = set(op.sql) | ({"sqlite"} if op.sqlite_check else set())
    comment = f"Bast: {op.action} {op.kind} {op.name} on {op.table}".encode("unicode_escape").decode("ascii")
    lines = [f"# {comment}", _DATABASE_CODE]
    lines.append(f"if bast_database not in {sorted(known)!r}:")
    fallback = f"{op.table}.{op.name}: no SQL for "
    lines.append(f"raise NotImplementedError({op.refused!r}.get(bast_database, {fallback!r} + bast_database))")
    lines.append("")
    if op.sql:
        lines.append(f"for bast_statement in {op.sql!r}.get(bast_database, ()):")
        lines.append("op.get_bind().exec_driver_sql(bast_statement)")
        lines.append("")
    if op.sqlite_check is not None:
        action, sql = op.sqlite_check
        lines.append("if bast_database == 'sqlite':")
        lines.append(
            "bast_kept = op.get_bind().exec_driver_sql("
            f"{_SQLITE_KEPT!r}, ({op.table!r},)).all()"
        )
        lines.append(f"with op.batch_alter_table({op.table!r}, recreate='always') as batch_op:")
        if action == "add":
            lines.append(f"batch_op.create_check_constraint(op.f({op.name!r}), {sql!r})")
        else:
            lines.append(f"batch_op.drop_constraint(op.f({op.name!r}), type_='check')")
        lines.append("")
        lines.append(
            "bast_present = {row[0] for row in op.get_bind().exec_driver_sql("
            f"{_SQLITE_NAMES!r}, ({op.table!r},)).all()}}"
        )
        lines.append("for bast_name, bast_statement in bast_kept:")
        lines.append("if bast_name not in bast_present:")
        lines.append("op.get_bind().exec_driver_sql(bast_statement)")
        lines.append("")
        lines.append("")
        lines.append("")
    return lines


_SQLITE_KEPT: Final = "SELECT name, sql FROM sqlite_master WHERE tbl_name = ? AND type IN ('index', 'trigger') AND sql IS NOT NULL"
_SQLITE_NAMES: Final = "SELECT name FROM sqlite_master WHERE tbl_name = ?"
"""A batch rebuild re-creates the indexes SQLite reflects; these find, and re-create, the expression indexes and
triggers it loses."""

_INDEX_NAMES: Final = {
    "postgresql": "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() AND tablename = :table",
    "sqlite": "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = :table",
    "mysql": "SELECT DISTINCT INDEX_NAME FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table",
    "mssql": "SELECT name FROM sys.indexes WHERE object_id = OBJECT_ID(:table) AND name IS NOT NULL",
}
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
"""The names the database has for a table's indexes (expression indexes too, which reflection skips on some
databases) and triggers. MariaDB reads MySQL's."""


def _names(connection: Connection, queries: dict[str, str], table: str) -> set[str]:
    name = connection.dialect.name
    query = queries.get("mysql" if name == "mariadb" else name)
    if query is None:
        return set()
    return {str(row[0]) for row in connection.execute(text(query), {"table": table})}


def _check_constraints(connection: Connection, inspector: Any, table: str) -> dict[str, str]:
    """The table's named CHECK constraints and their SQL, as the database has them. SQLAlchemy does not reflect
    them on SQL Server, so that one is read from its catalog."""
    if connection.dialect.name == "mssql":
        query = text("SELECT name, definition FROM sys.check_constraints WHERE parent_object_id = OBJECT_ID(:table)")
        return {str(row[0]): str(row[1]) for row in connection.execute(query, {"table": table})}
    return {
        str(c["name"]): str(c["sqltext"]) for c in inspector.get_check_constraints(table) if c.get("name")
    }


def _op_name(op: Any) -> str | None:
    name = getattr(op, "index_name", None) or getattr(op, "constraint_name", None)
    return None if name is None else str(name)


def _strip(operations: list[Any], tables: dict[str, set[str]]) -> list[Any]:
    """`operations` without the index and constraint changes Alembic wrote for names Bast manages (`tables`: by
    table, a model's declared index and check names and its `external` names), and without a declared check in a
    `create_table` (Bast adds it after the table, for every database)."""
    kept: list[Any] = []
    for op in operations:
        if isinstance(op, alembic_ops.ModifyTableOps) and op.table_name in tables:
            managed = tables[op.table_name]
            op.ops = [inner for inner in op.ops if _op_name(inner) not in managed]
            if not op.ops:
                continue
        elif isinstance(op, alembic_ops.CreateTableOp) and op.table_name in tables:
            managed = tables[op.table_name]
            op.columns = [
                item for item in op.columns if not (isinstance(item, CheckConstraint) and str(item.name) in managed)
            ]
        kept.append(op)
    return kept


def compare_table_schema(autogen_context: Any, upgrade_ops: Any, schemas: Any) -> Any:
    """The autogenerate step for a model's table-level schema, run after Alembic's own (`DispatchPriority.LAST`).

    Alembic's own changes to names Bast manages are taken out; then, by name, against the database's catalog:
    a declared index, check or trigger the table lacks is created (on a table this revision creates, all of them);
    a `ck_<table>_*` check the models no longer declare is dropped; nothing else is dropped, and a trigger never is.
    `external` names are left alone. Definitions are compared by name only: to change one, rename it.

    Registered on Alembic's shared comparators when this module is imported, which every project's `env.py` does,
    so no `env.py` needs changing."""
    connection = autogen_context.connection
    metadata = autogen_context.metadata
    if connection is None or metadata is None:
        return PriorityDispatchResult.CONTINUE
    database = "mariadb" if getattr(connection.dialect, "is_mariadb", False) else connection.dialect.name
    tables: dict[str, tuple[Table, str, Any]] = {}
    for table in autogen_context.sorted_tables:
        found = table_schema_of(table)
        if found is not None and table.schema is None:
            tables[table.name] = (table, found[0], found[1])
    if not tables:
        return PriorityDispatchResult.CONTINUE
    managed = {
        name: {str(index.name) for index in table.indexes if schema_object(index) is not None}
        | {str(c.name) for c in table.constraints if schema_object(c) is not None}
        | set(schema.external)
        for name, (table, _, schema) in tables.items()
    }
    upgrade_ops.ops = _strip(upgrade_ops.ops, managed)
    if database == "sqlite":
        upgrade_ops.ops = _keep_sqlite_objects(upgrade_ops.ops, set(tables))
    created = {op.table_name for op in upgrade_ops.ops if isinstance(op, alembic_ops.CreateTableOp)}
    dropped_by_alembic = {
        (op.table_name, name)
        for op in upgrade_ops.ops
        if isinstance(op, alembic_ops.ModifyTableOps)
        for name in _alembic_drops(op)
    }
    inspector = sa_inspect(connection)
    existing = set(inspector.get_table_names())
    added: list[Any] = []
    for name, (table, model, schema) in tables.items():
        if name not in created and name not in existing:
            continue  # left out by the app's include_object
        if not autogen_context.run_object_filters(table, name, "table", False, None):
            continue  # the app's include_object leaves this table alone
        new = name in created
        indexes: set[str] = set() if new else _names(connection, _INDEX_NAMES, name)
        triggers: set[str] = set() if new or not schema.triggers else _names(connection, _TRIGGER_NAMES, name)
        reflected_checks = {} if new else _check_constraints(connection, inspector, name)
        for check in table.constraints:
            if isinstance(check, CheckConstraint) and schema_object(check) is not None:
                if str(check.name) not in reflected_checks:
                    added.append(_check_ops(table, check))
        declared_checks = {str(c.name) for c in table.constraints if isinstance(c, CheckConstraint)}
        for check_name, sqltext in sorted(reflected_checks.items()):
            if check_name.startswith(f"ck_{name}_") and check_name not in declared_checks and check_name not in schema.external:
                if _PLAIN_NAME.fullmatch(check_name) is None:
                    warnings.warn(
                        f"{name}: the database has a check named {check_name!r}, which is not a plain name "
                        "(letters, digits and underscores); autogenerate leaves it alone: drop it by hand",
                        stacklevel=2,
                    )
                    continue
                added.append(_reflected_check_drop(name, database, check_name, sqltext))
        declared_indexes = {str(index.name) for index in table.indexes}
        unread = {} if new else _unread_indexes(connection, inspector, name)
        for index_name, create_sql in sorted(unread.items()):
            if index_name in declared_indexes or index_name in schema.external or (name, index_name) in dropped_by_alembic:
                continue
            if _PLAIN_NAME.fullmatch(index_name) is None:
                warnings.warn(
                    f"{name}: the database has an index named {index_name!r}, which is not a plain name "
                    "(letters, digits and underscores); autogenerate leaves it alone: drop it by hand",
                    stacklevel=2,
                )
                continue
            warnings.warn(
                f"{name}: the database has index {index_name!r}, which no model declares and Alembic cannot read: "
                "this revision drops it (name it in Meta.external to keep it)",
                stacklevel=2,
            )
            added.append(_reflected_index_drop(name, database, index_name, create_sql))
        for index in sorted(table.indexes, key=lambda i: str(i.name)):
            if schema_object(index) is not None and str(index.name) not in indexes:
                if autogen_context.run_object_filters(index, index.name, "index", False, None):
                    added.append(_index_ops(table, index))
        for trigger in schema.triggers:
            if trigger.name not in triggers:
                added.append(_trigger_ops(model, table, trigger))
    upgrade_ops.ops.extend(added)
    return PriorityDispatchResult.CONTINUE


def quiet_expression_index_warnings(autogen_context: Any, upgrade_ops: Any, schemas: Any) -> Any:
    """Before Alembic compares, silence its warnings that it cannot reflect a model's declared expression index
    (SQLite, MySQL): Bast compares those by name (`compare_table_schema`). Only those indexes' names are
    silenced; any other index still warns."""
    for table in autogen_context.sorted_tables:
        for index in table.indexes:
            found = schema_object(index)
            if found is not None and found.expression:
                # One filter per name: `filterwarnings` replaces an identical filter rather than adding another,
                # so the list does not grow from one autogenerate to the next.
                pattern = rf".*expression-based index '?{re.escape(str(index.name))}'?\b.*"
                warnings.filterwarnings("ignore", message=pattern)
    return PriorityDispatchResult.CONTINUE


_NO_ACTION_READ: Final = "bast_no_action_read_as_declared"  # set on an impl whose fix-up is wrapped
_LEFT_OUT_ON_DELETE: Final[dict[str, frozenset[str]]] = {
    "mssql": frozenset({"set null", "cascade", "restrict"}),
    "oracle": frozenset({"restrict"}),
}
"""Per dialect, the `ondelete` values Bast's DDL leaves out there (`bast.models.on_delete`)."""


def _foreign_key_target(fk: Any) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """A foreign key by what it joins: its table, its columns, and the table and column each one references
    (without a schema, which the database may report and the model leave out)."""
    return (
        str(fk.parent.name),
        tuple(str(key) for key in fk.column_keys),
        tuple(".".join(str(element.target_fullname).split(".")[-2:]) for element in fk.elements),
    )


def read_no_action_as_declared(
    conn_fks: Any, metadata_fks: Any, left_out: frozenset[str] = _LEFT_OUT_ON_DELETE["mssql"]
) -> None:
    """A reflected key with no ON DELETE (NO ACTION), matched to a model's key whose `ondelete` is one Bast's DDL
    leaves out on this database (`left_out`: on SQL Server SET NULL, CASCADE and RESTRICT, as Bast runs the
    action in the flush; on Oracle RESTRICT, which it has not), takes the model's `ondelete`: the database's NO
    ACTION is what the model asks for. As Alembic's own MySQL fix-up of RESTRICT (`alembic.ddl.mysql`)."""
    declared = {_foreign_key_target(fk): fk for fk in metadata_fks}
    for reflected in conn_fks:
        model_fk = declared.get(_foreign_key_target(reflected))
        if model_fk is None or reflected.ondelete is not None:
            continue
        if model_fk.ondelete is not None and str(model_fk.ondelete).lower() in left_out:
            reflected.ondelete = model_fk.ondelete


def read_sql_server_no_action(autogen_context: Any, upgrade_ops: Any, schemas: Any) -> Any:
    """Before Alembic compares, on SQL Server and Oracle: its foreign key fix-up (`correct_for_autogen_foreignkeys`)
    on this migration context's impl also runs `read_no_action_as_declared`, so a model's `on_delete` that the
    database's key cannot hold is not a change there. Only that impl instance is wrapped, and only once."""
    migration_context = autogen_context.migration_context
    impl = getattr(migration_context, "impl", None)
    left_out = None if impl is None else _LEFT_OUT_ON_DELETE.get(impl.dialect.name)
    if impl is None or left_out is None or getattr(impl, _NO_ACTION_READ, False):
        return PriorityDispatchResult.CONTINUE
    alembic_fixup = impl.correct_for_autogen_foreignkeys

    def correct_for_autogen_foreignkeys(conn_fks: Any, metadata_fks: Any) -> None:
        alembic_fixup(conn_fks, metadata_fks)
        read_no_action_as_declared(conn_fks, metadata_fks, left_out)

    setattr(impl, "correct_for_autogen_foreignkeys", correct_for_autogen_foreignkeys)
    setattr(impl, _NO_ACTION_READ, True)
    return PriorityDispatchResult.CONTINUE


_PLAIN_NAME: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

comparators.dispatch_for("schema", priority=DispatchPriority.FIRST)(quiet_expression_index_warnings)
comparators.dispatch_for("schema", priority=DispatchPriority.FIRST)(read_sql_server_no_action)
comparators.dispatch_for("schema", priority=DispatchPriority.LAST)(compare_table_schema)
