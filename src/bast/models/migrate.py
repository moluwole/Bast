"""Alembic hooks shared by the migration environment and `organizations:backfill`.

`render_item` writes Bast's column types as plain SQLAlchemy ones, so migrations do not depend on
Bast internals, and the timestamps' UTC server default as a per-dialect lookup the migration resolves
when it runs (a revision written against SQLite or PostgreSQL still gives UTC with microseconds on
MySQL, MariaDB and SQL Server). `compare_type` stops autogenerate reporting the same column as changed just because
a database reflects it under another name (MySQL's `TINYINT(1)` for a boolean, `LONGTEXT` for text).
"""

import re
import sys
from typing import Any, Literal, cast

from alembic.operations import ops as alembic_ops
from sqlalchemy import Boolean, DateTime, DefaultClause, Table, Text, event, text, types
from sqlalchemy.dialects import mssql, mysql, oracle, postgresql, sqlite
from sqlalchemy.engine import Connection, Dialect

from bast.database.dialect import _ddl_warning as ddl_warning  # pyright: ignore[reportPrivateUsage]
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
