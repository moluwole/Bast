"""Alembic hooks shared by the migration environment and `organizations:backfill`.

`render_item` writes Bast's column types as plain SQLAlchemy ones, so migrations do not depend on
Bast internals, and the timestamps' UTC server default as a per-dialect lookup the migration resolves
when it runs (a revision written against SQLite or PostgreSQL still gives UTC with microseconds on
MySQL, MariaDB and SQL Server). `compare_type` stops autogenerate reporting the same column as changed just because
a database reflects it under another name (MySQL's `TINYINT(1)` for a boolean, `LONGTEXT` for text).
"""

import copy
import dataclasses
import re
import sys
import warnings
from collections.abc import Callable, Iterator
from typing import Any, Final, Literal, cast

from alembic.autogenerate import render as alembic_render
from alembic.autogenerate import renderers
from alembic.autogenerate.compare import comparators
from alembic.operations import ops as alembic_ops
from alembic.util import CommandError, DispatchPriority, PriorityDispatchResult
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    DefaultClause,
    Float,
    Identity,
    Index,
    Integer,
    MetaData,
    Numeric,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    Table,
    Text,
    UniqueConstraint,
    event,
    text,
    types,
)
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import CompileError
from sqlalchemy.schema import AddConstraint, CreateIndex, DropConstraint, DropIndex
from sqlalchemy.dialects import mssql, mysql, oracle, postgresql, sqlite
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Connection, Dialect
from sqlalchemy.sql.elements import conv
from sqlalchemy.sql.schema import ColumnCollectionConstraint
from sqlalchemy.types import TypeEngine

from bast.database.dialect import _ddl_warning as ddl_warning  # pyright: ignore[reportPrivateUsage]
from bast.models.append_only import append_only_triggers
from bast.models.ddl import schema_object, switched_off_indexes, table_schema_of
from bast.models.table_schema import Trigger, statements
from bast.models.fields import (
    ID_TYPE,
    MSSQL_EXACT_COLLATION,
    MYSQL_COLLATION,
    UUID_TEXT_LENGTH,
    PortableUUID,
    UTCDateTime,
    _portable_string,  # pyright: ignore[reportPrivateUsage]
    server_utc_now,
)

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

    It also runs Bast's other rewrites of a revision: every project's `env.py` calls this function (it is written
    once, from the template, and never overwritten), so a step added here reaches the projects that exist already.

    - `key_app_wide_ai_limits`: the app-wide `bast_ai_limits` rows merged into one keyed 0;
    - `check_public_id_repeats`: a check for public ids held by more than one row, before a public id's key across
      the whole table is added;
    - `check_email_lower`: a check for emails that are not lower-case, before `ck_users_email_lower` is added;
    - `_drop_column_defaults`: a dropped column that has a database default is dropped with it on SQL Server;
    - `drop_default_nulls_distinct`: no `NULLS DISTINCT`, which PostgreSQL 12 to 14 cannot parse.
    """
    for container in (*script.upgrade_ops_list, *script.downgrade_ops_list):
        container.ops = _without_index_drops_of_dropped_tables(container.ops)
        container.ops = _drop_column_defaults(container.ops)
    key_app_wide_ai_limits(script)
    check_public_id_repeats(script)
    check_email_lower(script)
    drop_default_nulls_distinct(script)


_NULLS_NOT_DISTINCT: Final = "postgresql_nulls_not_distinct"


def drop_default_nulls_distinct(script: Any) -> None:
    """Remove `postgresql_nulls_not_distinct=False` from every unique constraint a revision makes, alone or in a
    `create_table`.

    SQLAlchemy reads the option back from PostgreSQL for every unique constraint, False included, so the downgrade
    that puts a dropped constraint or table back would say `UNIQUE NULLS DISTINCT`. That is the default on every
    version, and a syntax error before PostgreSQL 15 (ticket 17tnw2buh7k). True stays: without it the constraint
    would be a looser one. `script` is the `MigrationScript` Alembic hands `process_revision_directives`; it is
    changed in place."""
    for container in (*script.upgrade_ops_list, *script.downgrade_ops_list):
        for options in _unique_constraint_options(container.ops):
            if options.get(_NULLS_NOT_DISTINCT) is False:
                del options[_NULLS_NOT_DISTINCT]


def _unique_constraint_options(operations: list[Any]) -> Iterator[Any]:
    """The database options of each unique constraint `operations` make, as a mapping to change in place."""
    for op in operations:
        if isinstance(op, alembic_ops.CreateUniqueConstraintOp):
            yield op.kw
        elif isinstance(op, alembic_ops.CreateTableOp):
            yield from (item.dialect_kwargs for item in op.columns if isinstance(item, UniqueConstraint))
        elif isinstance(op, alembic_ops.OpContainer):
            yield from _unique_constraint_options(op.ops)


def unfilled_columns(directives: list[Any]) -> list[str]:
    """Every NOT NULL column with no database default the revisions in `directives` add to a table that exists
    (`column <table>.<name>`), for the warning `panther migration:create` prints: nothing fills the rows already
    there. A new table is created whole, never by an `add_column`."""
    found: list[str] = []

    def walk(operations: list[Any]) -> None:
        for op in operations:
            if isinstance(op, OrganizationColumnAddOp):  # the revision checks its table is empty first
                continue
            if isinstance(op, alembic_ops.AddColumnOp):
                if not op.column.nullable and op.column.server_default is None:
                    found.append(f"column {op.table_name}.{op.column.name}")
            elif isinstance(op, alembic_ops.OpContainer):
                walk(op.ops)

    for script in directives:
        for container in script.upgrade_ops_list:
            walk(container.ops)
    return found


# Alembic's own renderer, from its module: through the dispatcher a second import of this module would find ours.
_alembic_drop_column = alembic_render._drop_column  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001


def _drop_column_defaults(operations: list[Any]) -> list[Any]:
    """Mark each drop of a column that has a database default with `mssql_drop_default=True`, in place.

    SQL Server keeps a default as a constraint of its own, named by the server when the column was added, and
    refuses to drop a column one is on (error 5074); with the flag Alembic drops that constraint first. The other
    databases ignore the flag, so the revision runs on every one. The op stays a `DropColumnOp`, its `if_exists`
    and other keywords kept: every project's env.py lists a revision's drops by that exact class name, for the
    data-loss warning of `panther migration:create`."""
    for op in operations:
        if isinstance(op, alembic_ops.ModifyTableOps):
            _drop_column_defaults(op.ops)
        elif isinstance(op, alembic_ops.DropColumnOp) and op.to_column().server_default is not None:
            op.kw["mssql_drop_default"] = True
    return operations


@renderers.dispatch_for(alembic_ops.DropColumnOp, replace=True)
def _render_drop_column(autogen_context: Any, op: alembic_ops.DropColumnOp) -> str:
    """Alembic's `drop_column`, with `mssql_drop_default=True` when `_drop_column_defaults` set it (Alembic's own
    renderer leaves the op's keywords out). Only that keyword: another one's value may not be a Python literal."""
    text: str = _alembic_drop_column(autogen_context, op)
    if op.kw.get("mssql_drop_default") is not True:
        return text
    assert text.endswith(")"), text  # Alembic renders the call whole: the keyword goes before its closing parenthesis
    return text[:-1] + ", mssql_drop_default=True)"


class PublicIdRepeatsCheckOp(alembic_ops.MigrateOperation):
    """Count, before a model's public id gets its key across the whole table, the ids in `column` of `table` held by
    more than one row (on a tenant model, rows of different organizations: the old key was per organization), and
    note the table if any is. `PublicIdRepeatsStopOp`, after every check, stops the upgrade if any table was noted.
    The note names the table, the column and how many ids repeat, never an id (migration output ends up in CI and
    deploy logs). Rendered as plain Alembic code (`_render_public_id_repeats_check`): a revision imports nothing
    from Bast. `first` starts the list of notes: `public_id_repeats_checks` sets it on the first check."""

    def __init__(self, table: str, column: str, schema: str | None = None, *, first: bool = False) -> None:
        self.table = table
        self.column = column
        self.schema = schema
        self.first = first

    def reverse(self) -> alembic_ops.MigrateOperation:
        # `check_public_id_repeats` adds it to an upgrade after autogenerate has made the downgrade from the
        # upgrade's reverse, so nothing reverses it; a downgrade needs no check (the per-organization key is looser).
        raise NotImplementedError("a public id repeats check has no reverse: the downgrade needs none")

    def to_diff_tuple(self) -> tuple[Any, ...]:
        return ("check_public_id_repeats", self.schema, self.table, self.column)


class PublicIdRepeatsStopOp(alembic_ops.MigrateOperation):
    """Stop the upgrade if a `PublicIdRepeatsCheckOp` before it noted a table: one Alembic `CommandError` with a line
    per noted table, then a line pointing to UPGRADE.md, which gives the query that lists the ids."""

    def reverse(self) -> alembic_ops.MigrateOperation:
        raise NotImplementedError("a public id repeats stop has no reverse: the downgrade needs none")

    def to_diff_tuple(self) -> tuple[Any, ...]:
        return ("stop_on_public_id_repeats",)


_REPEATS_GUIDE = (
    "A public id must be unique across the whole table.",
    " See 'Public ids unique across the whole table' in UPGRADE.md.",
)


def public_id_repeats_checks(columns: list[tuple[str, str]]) -> list[alembic_ops.MigrateOperation]:
    """A check for each `(table, column)`, then the step that stops the upgrade if any found repeats; none if
    `columns` is empty."""
    if not columns:
        return []
    checks = [PublicIdRepeatsCheckOp(table, column, first=index == 0) for index, (table, column) in enumerate(columns)]
    return [*checks, PublicIdRepeatsStopOp()]


def _braces_kept(name: str) -> str:
    """`name` as literal text in the rendered f-string: its braces doubled."""
    return name.replace("{", "{{").replace("}", "}}")


@renderers.dispatch_for(PublicIdRepeatsCheckOp)
def _render_public_id_repeats_check(autogen_context: Any, op: PublicIdRepeatsCheckOp) -> list[str]:
    table, column = op.table, op.column
    comment = f"Bast: count the public ids in {table}.{column} held by more than one row"
    note = (
        f"{_braces_kept(table)}: {{bast_repeated}} public id(s) in column {_braces_kept(column)} are held by more "
        "than one row"
    )
    # Alembic writes these lines through Mako's Python printer, which indents the line after one ending in `:` and
    # ends the block at the blank lines (as `_render_sqlite_keep` relies on too): no indentation is written here.
    # A `%` in a name needs nothing more: on a driver that formats with `%` even with no parameters (MySQL and
    # MariaDB's asyncmy, aiomysql), the dialect's `quote` doubles it, as for every identifier SQLAlchemy writes.
    return [
        f"# {comment.encode('unicode_escape').decode('ascii')}",
        *(["bast_repeats = []"] if op.first else []),
        "bast_quote = op.get_bind().dialect.identifier_preparer.quote",
        "bast_repeated = op.get_bind().exec_driver_sql(",
        f"    'SELECT COUNT(*) FROM (SELECT ' + bast_quote({column!r}) + ' FROM ' + bast_quote({table!r})",
        f"    + ' GROUP BY ' + bast_quote({column!r}) + ' HAVING COUNT(*) > 1) bast_repeated'",
        ").scalar()",
        "if bast_repeated:",
        f"bast_repeats.append(f{note!r})",
        "",
        "",
    ]


@renderers.dispatch_for(PublicIdRepeatsStopOp)
def _render_public_id_repeats_stop(autogen_context: Any, op: PublicIdRepeatsStopOp) -> list[str]:
    # `CommandError`, an Alembic class (a revision imports nothing from Bast): `panther migration:run` shows it as
    # an error message, where any other exception is a traceback.
    autogen_context.imports.add("from alembic.util import CommandError")
    return [
        "# Bast: stop, before any change, if a public id is held by more than one row",
        "if bast_repeats:",
        "raise CommandError(",
        "    '\\n'.join(bast_repeats) + '\\n'",
        f"    + {_REPEATS_GUIDE[0]!r}",
        f"    {_REPEATS_GUIDE[1]!r}",
        ")",
        "",
        "",
    ]


def check_public_id_repeats(script: Any) -> None:
    """Check for repeated public ids before a revision's upgrade adds a public id's key across the whole table.

    A tenant model's public id was unique per organization (`uq_<table>_organization_id_<field>`); it is now unique
    across the whole table (`uq_<table>_<field>`, ticket 17tnw2bu6zd). For an existing table autogenerate writes
    the key's change in a `ModifyTableOps`; in each one (main schema) that adds a unique constraint or unique index
    over exactly a model's public id column (the registry's models), this puts a `PublicIdRepeatsCheckOp` at the
    top of the upgrade, then one `PublicIdRepeatsStopOp` (every check, and the stop, before any change), and moves
    the adds before the operations' drops, so on a database whose DDL is not transactional (MySQL, MariaDB) an
    add that fails leaves the old key in place. One run names every table that has repeats. A new table
    (`CreateTableOp`) has no rows: no check. A `ModifyTableOps` that adds the column itself is left alone too (the
    column has no ids yet).

    The downgrade is left as it is: it puts back the per-organization key, which is looser. Not idempotent (a
    second run adds a second check), so it has one caller, `drop_tables_whole`. `script` is the `MigrationScript`
    Alembic hands `process_revision_directives`; it is changed in place.
    """
    from bast.models import registry  # here: the registry imports the models, which this module's callers load

    public_ids = {
        model.__bast__.table_name: public_id  # a model whose feature is off has no table: none of its ops are here
        for model in registry.models.values()
        if (public_id := model.__bast__.public_id) is not None
    }
    for container in script.upgrade_ops_list:
        columns: list[tuple[str, str]] = []
        for op in container.ops:
            column = _tablewide_public_id(op, public_ids)
            if column is not None:
                columns.append((op.table_name, column))
                op.ops = _adds_before_drops(op.ops, column)
        # Every check before any change: on MySQL and MariaDB each DDL statement commits, so a repeat found in a
        # later table must stop the revision before an earlier table's key has moved (a re-run would find it there).
        # The stop comes after every check, so one run names every table that has repeats.
        container.ops = [*public_id_repeats_checks(columns), *container.ops]


def _tablewide_public_id(op: Any, public_ids: dict[str, str]) -> str | None:
    """The public id column whose key across the table `op` adds to an existing table, if it adds one."""
    if not isinstance(op, alembic_ops.ModifyTableOps) or op.schema is not None:
        return None
    column = public_ids.get(op.table_name)
    if column is None:
        return None
    if any(isinstance(inner, alembic_ops.AddColumnOp) and inner.column.name == column for inner in op.ops):
        return None
    return column if any(_adds_key_over(inner, column) for inner in op.ops) else None


def _adds_key_over(op: Any, column: str) -> bool:
    if isinstance(op, alembic_ops.CreateIndexOp):
        return bool(op.unique) and _column_names(op.columns) == [column]
    if isinstance(op, alembic_ops.CreateUniqueConstraintOp):
        return _column_names(op.columns) == [column]
    return False


def _column_names(columns: Any) -> list[str]:
    return [str(getattr(item, "name", item)) for item in columns]


def _adds_before_drops(operations: list[Any], column: str) -> list[Any]:
    adds = [inner for inner in operations if _adds_key_over(inner, column)]
    rest = [inner for inner in operations if not _adds_key_over(inner, column)]
    drops = (alembic_ops.DropConstraintOp, alembic_ops.DropIndexOp)
    first_drop = next((at for at, inner in enumerate(rest) if isinstance(inner, drops)), None)
    if first_drop is None:
        return operations
    return [*rest[:first_drop], *adds, *rest[first_drop:]]


_EMAIL_LOWER_GUIDE = "An account's email must be lower-case. See 'Lower-case emails in users' in UPGRADE.md."


class EmailLowerCheckOp(alembic_ops.MigrateOperation):
    """Stop the upgrade, before any change, if a row of `table` (the users table) has an `email` that is not
    lower-case by the database's own `lower()`, which is what `ck_<table>_email_lower` refuses: one Alembic
    `CommandError` naming the table and how many rows, never an address (migration output ends up in CI and deploy
    logs), then a line pointing to UPGRADE.md, which gives the queries that list them. Soft-deleted rows count: the
    check covers every row. Rendered as plain Alembic code (`_render_email_lower_check`): a revision imports nothing
    from Bast."""

    def __init__(self, table: str, column: str = "email") -> None:
        self.table = table
        self.column = column

    def reverse(self) -> alembic_ops.MigrateOperation:
        # `check_email_lower` adds it to an upgrade after autogenerate has made the downgrade, so nothing reverses
        # it; the downgrade drops the check and needs none.
        raise NotImplementedError("an email lower-case check has no reverse: the downgrade needs none")

    def to_diff_tuple(self) -> tuple[Any, ...]:
        return ("check_email_lower", self.table, self.column)


@renderers.dispatch_for(EmailLowerCheckOp)
def _render_email_lower_check(autogen_context: Any, op: EmailLowerCheckOp) -> list[str]:
    autogen_context.imports.add("from alembic.util import CommandError")
    table, column = op.table, op.column
    comment = f"Bast: count the {table} rows whose {column} is not lower-case, and stop before any change if any is"
    note = f"{_braces_kept(table)}: {{bast_mixed}} row(s) have an email that is not lower-case\n"
    # As `_render_public_id_repeats_check`: no indentation here, Mako's printer indents after a line ending in `:`.
    return [
        f"# {comment.encode('unicode_escape').decode('ascii')}",
        "bast_quote = op.get_bind().dialect.identifier_preparer.quote",
        "bast_mixed = op.get_bind().exec_driver_sql(",
        f"    'SELECT COUNT(*) FROM ' + bast_quote({table!r}) + ' WHERE ' + bast_quote({column!r})",
        f"    + ' <> lower(' + bast_quote({column!r}) + ')'",
        ").scalar()",
        "if bast_mixed:",
        f"raise CommandError(f{note!r} + {_EMAIL_LOWER_GUIDE!r})",
        "",
        "",
    ]


def check_email_lower(script: Any) -> None:
    """Count the users rows whose email is not lower-case before a revision's upgrade adds `ck_<users>_email_lower`
    (ticket 17tnw2bv189) to an existing table, and stop if there are any.

    The check comes as a `SchemaObjectOp` (`_check_ops`); where an upgrade adds it and does not create the table in
    the same revision (a new table has no rows), this puts an `EmailLowerCheckOp` at the top of the upgrade: before
    any change, as on MySQL and MariaDB each DDL statement commits. The downgrade is left as it is (it drops the
    check). Not idempotent, so it has one caller, `drop_tables_whole`. `script` is the `MigrationScript` Alembic
    hands `process_revision_directives`; it is changed in place."""
    from bast.models import registry  # here: the registry imports the models, which this module's callers load

    user = registry.models.get("User")  # by name: importing `bast.auth` needs the `auth` extra; a model name is unique
    if user is None or user.__module__ != "bast.auth.models":
        return
    table = user.__bast__.table_name
    name = f"ck_{table}_email_lower"
    for container in script.upgrade_ops_list:
        created = any(isinstance(op, alembic_ops.CreateTableOp) and op.table_name == table for op in container.ops)
        adds = any(
            isinstance(op, SchemaObjectOp) and (op.table, op.kind, op.name, op.action) == (table, "check", name, "add")
            for op in container.ops
        )
        if adds and not created:
            container.ops = [EmailLowerCheckOp(table), *container.ops]


ORGANIZATION_COLUMN = "organization_id"
# Tables that must be empty too when `organizations` comes on without a backfill: a user would be left with no
# membership, and an app-wide role in `user_roles` would be lost (the backfill turns both into memberships).
_ORGANIZATIONS_ALSO_EMPTY = ("users", "user_roles")
_ORGANIZATIONS_EMPTY_GUIDE = (
    "This revision turns organizations on for empty tables only. Delete it and run "
    "`panther organizations:backfill --name <organization name>` instead."
)


class OrganizationColumnAddOp(alembic_ops.AddColumnOp):
    """An `add_column` of `organization_id` to a table that exists, written because that table was empty
    (`guard_organization_columns`); an `OrganizationsEmptyCheckOp` first in the upgrade keeps it so.

    It renders as Alembic's own `add_column` (the renderers dispatch on the class's MRO). Its class name is not
    `AddColumnOp` on purpose: the env.py of a project scaffolded before 17tnw2bv7xa refuses every op of that exact
    name adding `organization_id`, and an earlier build's `_unfilled` hook would warn about it, though nothing is
    there to fill."""


class OrganizationsEmptyCheckOp(alembic_ops.MigrateOperation):
    """Stop the upgrade, before any change, if any of `tables` (`(name, schema)` pairs) exists and has a row: the
    revision adds `NOT NULL organization_id` to tables that were empty when it was written, and the database it runs
    on may not be the one it was written against. One Alembic `CommandError` naming the tables, never a value
    (migration output ends up in CI and deploy logs), then the way to the backfill. Rendered as plain Alembic and
    SQLAlchemy code (`_render_organizations_empty_check`): a revision imports nothing from Bast."""

    def __init__(self, tables: tuple[tuple[str, str | None], ...]) -> None:
        self.tables = tables

    def reverse(self) -> alembic_ops.MigrateOperation:
        # `guard_organization_columns` adds it to an upgrade after autogenerate has made the downgrade, so nothing
        # reverses it; the downgrade drops the columns and needs none.
        raise NotImplementedError("an organizations emptiness check has no reverse: the downgrade needs none")

    def to_diff_tuple(self) -> tuple[Any, ...]:
        return ("check_organizations_empty", self.tables)


# Rendered into the checks below: one SELECT of a constant, at most one row, from the table (SQL Server reads it
# `WITH (TABLOCK, HOLDLOCK)`, a shared table lock held to the end of the run's transaction).
_ROW_QUERY = (
    "sa.select(sa.literal_column('1')).select_from({table})"
    ".with_hint({table}, 'WITH (TABLOCK, HOLDLOCK)', 'mssql').limit(1)"
)


@renderers.dispatch_for(OrganizationsEmptyCheckOp)
def _render_organizations_empty_check(autogen_context: Any, op: OrganizationsEmptyCheckOp) -> list[str]:
    autogen_context.imports.add("from alembic.util import CommandError")
    # As `_render_public_id_repeats_check`: no indentation here, Mako's printer indents after a line ending in `:`.
    # No nested block: the printer ends a block only at a blank line. PostgreSQL locks the tables against writes
    # (SHARE MODE, held to the end of the run's transaction) before reading them, SQL Server as it reads them.
    return [
        "# Bast: stop, before any change, if a table turning organizations on needs to be empty has a row",
        "bast_bind = op.get_bind()",
        "bast_inspector = sa.inspect(bast_bind)",
        "bast_tables = [",
        "    ((schema + '.' if schema else '') + name, sa.table(name, schema=schema))",
        f"    for name, schema in {op.tables!r}",
        "    if bast_inspector.has_table(name, schema=schema)",
        "]",
        "if bast_tables and bast_bind.dialect.name == 'postgresql':",
        "op.execute('LOCK TABLE ' + ', '.join(bast_bind.dialect.identifier_preparer.format_table(table) "
        "for _, table in bast_tables) + ' IN SHARE MODE')",
        "",
        "bast_filled = [",
        "    name",
        "    for name, table in bast_tables",
        f"    if bast_bind.execute({_ROW_QUERY.format(table='table')}).first() is not None",
        "]",
        "if bast_filled:",
        f"raise CommandError('Tables with rows: ' + ', '.join(bast_filled) + '. ' + {_ORGANIZATIONS_EMPTY_GUIDE!r})",
        "",
        "",
    ]


class OrganizationTableEmptyCheckOp(alembic_ops.MigrateOperation):
    """Stop the upgrade if `table` has a row, right before its `organization_id` is added. MySQL and MariaDB commit
    each DDL statement on its own and lock nothing between the first check (`OrganizationsEmptyCheckOp`) and a
    later table's ADD COLUMN, so a row written meanwhile would get the column's implicit default; checked again
    here, that window is one statement wide. Rendered as plain Alembic and SQLAlchemy code."""

    def __init__(self, table: str, schema: str | None) -> None:
        self.table = table
        self.schema = schema

    def reverse(self) -> alembic_ops.MigrateOperation:
        raise NotImplementedError("an organizations emptiness check has no reverse: the downgrade needs none")

    def to_diff_tuple(self) -> tuple[Any, ...]:
        return ("check_organization_table_empty", self.table, self.schema)


_ORGANIZATIONS_PARTLY_RUN = (
    " On MySQL and MariaDB, the changes this revision made before this table stay: see "
    "'The organizations revision finds rows' in the CLI troubleshooting guide."
)


@renderers.dispatch_for(OrganizationTableEmptyCheckOp)
def _render_organization_table_empty_check(autogen_context: Any, op: OrganizationTableEmptyCheckOp) -> list[str]:
    autogen_context.imports.add("from alembic.util import CommandError")
    name = f"{op.schema}.{op.table}" if op.schema else op.table
    message = f"Tables with rows: {name}. {_ORGANIZATIONS_EMPTY_GUIDE}{_ORGANIZATIONS_PARTLY_RUN}"
    return [
        f"# Bast: check {name} is still empty right before its organization_id (MySQL commits each change on its own)",
        f"bast_table = sa.table({op.table!r}, schema={op.schema!r})",
        f"if op.get_bind().execute({_ROW_QUERY.format(table='bast_table')}).first() is not None:",
        f"raise CommandError({message!r})",
        "",
        "",
    ]


def _organization_column_adds(operations: list[Any]) -> list[alembic_ops.AddColumnOp]:
    found: list[alembic_ops.AddColumnOp] = []
    for op in operations:
        if _is_organization_add(op):
            found.append(op)
        elif isinstance(op, alembic_ops.OpContainer):
            found.extend(_organization_column_adds(op.ops))
    return found


def _is_organization_add(op: Any) -> bool:
    return type(op) is alembic_ops.AddColumnOp and op.column.name == ORGANIZATION_COLUMN


def _as_guarded(operations: list[Any]) -> list[Any]:
    """`operations` with each `add_column` of `organization_id` an `OrganizationColumnAddOp`, right after an
    `OrganizationTableEmptyCheckOp` of its table: a table's ops (`ModifyTableOps`) are split there, the check
    between the two parts, as an op inside them would render within a batch block."""
    guarded: list[Any] = []
    for op in operations:
        if _is_organization_add(op):
            guarded += [OrganizationTableEmptyCheckOp(op.table_name, op.schema), op]
            op.__class__ = OrganizationColumnAddOp  # every attribute kept (it adds none), whatever Alembic's version
        elif isinstance(op, alembic_ops.ModifyTableOps) and any(_is_organization_add(o) for o in op.ops):
            at = next(i for i, o in enumerate(op.ops) if _is_organization_add(o))
            if at:
                guarded.append(alembic_ops.ModifyTableOps(op.table_name, op.ops[:at], schema=op.schema))
            add = cast(alembic_ops.AddColumnOp, op.ops[at])
            guarded.append(OrganizationTableEmptyCheckOp(add.table_name, add.schema))
            add.__class__ = OrganizationColumnAddOp
            op.ops = op.ops[at:]
            guarded.append(op)
        else:
            guarded.append(op)
    return guarded


def guard_organization_columns(connection: Connection, directives: list[Any]) -> list[str]:
    """Turning `organizations` on adds `organization_id` to tables that exist: allowed while they and the users
    tables are empty (17tnw2bv7xa), else the existing rows need `panther organizations:backfill`.

    Returns the tables (of those, and `users` and `user_roles` where they exist) that have a row, leaving
    `directives` as they are: the caller refuses. When none has, each such `add_column` becomes an
    `OrganizationColumnAddOp` and an `OrganizationsEmptyCheckOp` goes first in the upgrade, which checks the same
    tables again when it runs. Call it only with `organizations` on, from `panther migration:create`'s own hook,
    which Alembic runs before every project's env.py (whose own refusal it so gets past)."""
    inspector = sa_inspect(connection)
    for script in directives:
        for container in script.upgrade_ops_list:
            adds = _organization_column_adds(container.ops)
            if not adds:
                continue
            schemas = {op.schema for op in adds}
            tables = [(op.table_name, op.schema) for op in adds]
            tables += [(name, schema) for schema in sorted(schemas, key=str) for name in _ORGANIZATIONS_ALSO_EMPTY]
            tables = [pair for pair in dict.fromkeys(tables) if inspector.has_table(pair[0], schema=pair[1])]
            filled = [name for name, schema in tables if _has_a_row(connection, name, schema)]
            if filled:
                return filled
            container.ops = [OrganizationsEmptyCheckOp(tuple(tables)), *_as_guarded(container.ops)]
    return []


def _has_a_row(connection: Connection, name: str, schema: str | None) -> bool:
    from sqlalchemy import Integer, literal_column, select, table

    query = select(literal_column("1", Integer)).select_from(table(name, schema=schema)).limit(1)
    return connection.execute(query).first() is not None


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


def _undeclared_append_only(table: str, triggers: set[str]) -> list[Trigger]:
    """Those Bast makes for an append-only `table` (`bast.models.append_only`) among `triggers`, the names of the
    triggers the database has on it and no model declares."""
    return [trigger for trigger in append_only_triggers(table) if trigger.name in triggers]


def _with_append_only_drops(connection: Connection, operations: list[Any]) -> list[Any]:
    """`operations` with the triggers of an append-only table dropped just before the table is: a DROP TABLE leaves
    PostgreSQL's function behind, and the downgrade that creates the table again must protect it again."""
    kept: list[Any] = []
    for op in operations:
        if isinstance(op, alembic_ops.DropTableOp) and op.schema is None:
            for trigger in _undeclared_append_only(op.table_name, _names(connection, _TRIGGER_NAMES, op.table_name)):
                kept.append(_trigger_ops(op.table_name, op.table_name, trigger).reverse())
        kept.append(op)
    return kept


def _trigger_ops(model: str, table: str, trigger: Trigger) -> SchemaObjectOp:
    label = f"{model}.Meta.triggers: {trigger.name}"
    create = statements(label, trigger.create, "create")
    drop = statements(label, trigger.drop, "drop")
    refused = {
        database: f"{label}: no SQL for {database} (it has SQL for {', '.join(create)})"
        for database in _SCHEMA_DIALECTS
        if database not in create
    }
    return _paired(
        SchemaObjectOp(table, "trigger", trigger.name, "create", create, refused),
        SchemaObjectOp(table, "trigger", trigger.name, "drop", drop, refused),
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


def _strip(
    operations: list[Any], tables: dict[str, set[str]], columns: dict[str, set[str]] | None = None
) -> list[Any]:
    """`operations` without the index and constraint changes Alembic wrote for names Bast manages (`tables`: by
    table, a model's declared index and check names and its `external` names), without a declared check in a
    `create_table` (Bast adds it after the table, for every database), and without a drop of a column Bast's own
    index keeps (`columns`: by table, MariaDB's column of a case-form index, `bast.models.ddl.SchemaObject`)."""
    kept: list[Any] = []
    for op in operations:
        if isinstance(op, alembic_ops.ModifyTableOps) and op.table_name in tables:
            managed = tables[op.table_name]
            hidden = (columns or {}).get(op.table_name, set())
            op.ops = [
                inner
                for inner in op.ops
                if _op_name(inner) not in managed
                and not (isinstance(inner, alembic_ops.DropColumnOp) and inner.column_name in hidden)
            ]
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
    a `ck_<table>_*` check the models no longer declare is dropped, and so are the triggers Bast made for a model that
    is no longer append-only, or whose table this revision drops (`_undeclared_append_only`); nothing else is dropped,
    and an app's own trigger never is. `external` names are left alone. Definitions are compared by name only: to change one, rename it.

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
    upgrade_ops.ops = _with_append_only_drops(connection, upgrade_ops.ops)
    if not tables:
        return PriorityDispatchResult.CONTINUE
    switched_off = {name: switched_off_indexes(table) for name, (table, _, _) in tables.items()}
    managed = {
        name: {str(index.name) for index in table.indexes if schema_object(index) is not None}
        | {str(c.name) for c in table.constraints if schema_object(c) is not None}
        | {str(index.name) for _, index in switched_off[name]}
        | set(schema.external)
        for name, (table, _, schema) in tables.items()
    }
    # MariaDB keeps a case-form index on an invisible column of the index's name, which Alembic reflects: not a drop.
    hidden = {
        name: {
            str(index.name)
            for index in (*table.indexes, *(index for _, index in switched_off[name]))
            if (found := schema_object(index)) and found.case_form
        }
        for name, (table, _, _) in tables.items()
    } if database == "mariadb" else {}
    upgrade_ops.ops = _strip(upgrade_ops.ops, managed, hidden)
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
    lifted: list[Any] = []
    for name, (table, model, schema) in tables.items():
        if name not in created and name not in existing:
            continue  # left out by the app's include_object
        if not autogen_context.run_object_filters(table, name, "table", False, None):
            continue  # the app's include_object leaves this table alone
        new = name in created
        indexes: set[str] = set() if new else _names(connection, _INDEX_NAMES, name)
        triggers: set[str] = set() if new else _names(connection, _TRIGGER_NAMES, name)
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
        off = {str(index.name) for _, index in switched_off[name]}
        for index_name, create_sql in sorted(unread.items()):
            if (
                index_name in declared_indexes
                or index_name in off
                or index_name in schema.external
                or (name, index_name) in dropped_by_alembic
            ):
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
        for shadow, index in switched_off[name]:  # a setting turned it off: Bast's drop, and the downgrade's create
            if str(index.name) in indexes and str(index.name) not in declared_indexes:
                added.append(_index_ops(shadow, index).reverse())
        for trigger in schema.triggers:
            if trigger.name not in triggers:
                added.append(_trigger_ops(model, name, trigger))
        gone = _undeclared_append_only(name, triggers - {t.name for t in schema.triggers} - set(schema.external))
        if gone:
            warnings.warn(
                f"{name}: {model} is no longer append-only: this revision drops the triggers Bast made for it, "
                f"{', '.join(t.name for t in gone)}, and saved rows can be changed and deleted once it has run "
                "(name them in Meta.external to keep them)",
                stacklevel=2,
            )
            lifted += [_trigger_ops(model, name, trigger).reverse() for trigger in gone]
    upgrade_ops.ops[:0] = lifted  # before any change of the table, so the downgrade puts them back last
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


def compare_sqlserver_public_id_keys(autogen_context: Any, upgrade_ops: Any, schemas: Any) -> Any:
    """On SQL Server, the change of a model's public id key from per organization to across the whole table
    (ticket 17tnw2bu6zd), which Alembic cannot see there: SQL Server's dialect does not reflect unique constraints
    (`get_unique_constraints` is not implemented), so Alembic compares none, and never adds or drops one.

    For each existing table (main schema) of a model with a public id whose declared key over exactly that column
    (`uq_<table>_<field>`) the table lacks, this adds it and drops the per-organization key an earlier Bast made
    (`uq_<table>_organization_id_<field>`, over `organization_id` and the field), if the table has it: one
    `ModifyTableOps`, whose check `check_public_id_repeats` then writes first. Nothing else is compared: once the
    key is there, the next autogenerate finds nothing. Registered on Alembic's shared comparators, after Alembic's
    own (`DispatchPriority.LAST`), as `compare_table_schema` is."""
    connection = autogen_context.connection
    if connection is None or autogen_context.metadata is None or connection.dialect.name != "mssql":
        return PriorityDispatchResult.CONTINUE
    from bast.models import registry  # here: the registry imports the models, which this module's callers load

    public_ids = {
        model.__bast__.table_name: public_id
        for model in registry.models.values()
        if (public_id := model.__bast__.public_id) is not None
    }
    inspector = sa_inspect(connection)
    existing = set(inspector.get_table_names())
    for table in autogen_context.sorted_tables:
        column = public_ids.get(table.name)
        if column is None or table.schema is not None or table.name not in existing:
            continue
        key = next(
            (
                item
                for item in table.constraints
                if isinstance(item, UniqueConstraint) and [c.name for c in item.columns] == [column]
            ),
            None,
        )
        if key is None or not autogen_context.run_object_filters(table, table.name, "table", False, None):
            continue
        if column not in {item["name"] for item in inspector.get_columns(table.name)}:
            continue  # the column is new: Alembic adds it, with its key
        reflected = _sqlserver_unique_keys(connection, table.name)
        if str(key.name) in reflected:
            continue
        operations: list[Any] = [alembic_ops.CreateUniqueConstraintOp.from_constraint(key)]
        old = f"uq_{table.name}_organization_id_{column}"
        declared = {str(item.name) for item in table.constraints} | {str(index.name) for index in table.indexes}
        if old not in declared and old in reflected and reflected[old][0] == ("organization_id", column):
            operations.append(_old_public_id_key_drop(table.name, old, column, is_constraint=reflected[old][1]))
        upgrade_ops.ops.append(alembic_ops.ModifyTableOps(table.name, operations))
    return PriorityDispatchResult.CONTINUE


_SQLSERVER_UNIQUE_KEYS: Final = (
    "SELECT i.name, i.is_unique_constraint, c.name FROM sys.indexes i "
    "JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id "
    "JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id "
    "WHERE i.object_id = OBJECT_ID(:table) AND i.is_unique = 1 AND i.is_primary_key = 0 AND ic.is_included_column = 0 "
    "ORDER BY i.name, ic.key_ordinal"
)


def _sqlserver_unique_keys(connection: Connection, table: str) -> dict[str, tuple[tuple[str, ...], bool]]:
    """`table`'s unique keys on SQL Server: name -> (columns in order, whether it is a constraint, not an index)."""
    found: dict[str, tuple[tuple[str, ...], bool]] = {}
    quoted = connection.dialect.identifier_preparer.quote(table)
    for name, is_constraint, column in connection.execute(text(_SQLSERVER_UNIQUE_KEYS), {"table": quoted}):
        columns, _ = found.get(str(name), ((), bool(is_constraint)))
        found[str(name)] = ((*columns, str(column)), bool(is_constraint))
    return found


def _old_public_id_key_drop(table: str, name: str, column: str, *, is_constraint: bool) -> Any:
    """The drop of an earlier Bast's per-organization public id key, made from its definition so the downgrade
    can create it again."""
    scratch = Table(table, MetaData(), Column("organization_id", types.Integer()), Column(column, types.String()))
    if is_constraint:
        return alembic_ops.DropConstraintOp.from_constraint(
            UniqueConstraint(scratch.c.organization_id, scratch.c[column], name=name)
        )
    return alembic_ops.DropIndexOp.from_index(Index(name, scratch.c.organization_id, scratch.c[column], unique=True))


_PLAIN_NAME: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

comparators.dispatch_for("schema", priority=DispatchPriority.FIRST)(quiet_expression_index_warnings)
comparators.dispatch_for("schema", priority=DispatchPriority.FIRST)(read_sql_server_no_action)
comparators.dispatch_for("schema", priority=DispatchPriority.LAST)(compare_table_schema)
comparators.dispatch_for("schema", priority=DispatchPriority.LAST)(compare_sqlserver_public_id_keys)


# --- The downgrade of a dropped table or column, with Bast's own types (17tnw2bv8eh) -------------------------------
#
# The downgrade of a dropped table or column, with Bast's own types (`panther migration:create`).
#
# For a revision that drops a table or a column, Alembic writes the downgrade that puts it back from what the
# database it ran on reflects: `sa.DATETIME()`, `sa.INTEGER()`, a 36-character string for a public id, an unnamed
# primary key. Those are that database's spellings, so the revision could not be rolled back on another one
# (PostgreSQL has no `datetime` type). `portable_rollbacks` gives each such column the type and database default
# Bast's models render, which work on every supported database:
#
# - a table of one of Bast's own modules that the app's features now turn off (`user_roles` once `organizations`
#   is on) is rebuilt from Bast's own definition of it;
# - any other column gets the Bast type that is stored the way the database reflects it (see `_bast_type`);
# - the primary key gets its name from the naming convention, and a table keyed by `id` keeps SQLite's AUTOINCREMENT.
#
# A column no Bast type is stored as gets SQLAlchemy's own portable type when the database the revision is
# generated on writes it back as the very type it reflected (an INTEGER, a SMALLINT, a BLOB: `_portable_generic`).
# A column with no form that works everywhere (a native enum, an identity column that is not the id, a database
# default Bast does not write) keeps what that database reflects (17tnw2bvm2u): `migration:create` warns, a comment
# goes above its line, and the downgrade starts with a check that stops on any other database. Only a column the
# database reads back with no type at all is refused by name. The restored column is not always the very column
# that was dropped: off PostgreSQL, a 36-character string is taken for a public id only when it has the app's
# public id name.

_UTC_NOW_SPELLINGS: Final = frozenset(
    {"current_timestamp", "now()", "utc_timestamp(6)", "utc_timestamp()", "utc_timestamp", "sysutcdatetime()"}
)
"""How the supported databases reflect `server_utc_now()`, lower-cased, outer parentheses removed."""
_CAST: Final = re.compile(r"::[a-z_ ]+(\(\d+\))?(\[\])?$")
"""A PostgreSQL cast at the end of a reflected default (`'active'::character varying`)."""
_NUMBER: Final = re.compile(r"-?\d+(\.\d+)?")
_QUOTED: Final = re.compile(r"'((?:[^']|'')*)'")
"""One SQL string literal, whole: anything else (`'a' || 'b'`) is an expression."""


class UnportableRollback(CommandError):
    """A dropped column no database could be given back: its database read it back with no type."""


FallbackReason = Literal["type", "identity", "default"]


@dataclasses.dataclass(frozen=True)
class RollbackFallback:
    """A dropped column whose rollback puts it back as the database the revision was generated on stores it, since it
    has no form that works on every database (17tnw2bvm2u). `reasons`: its type (`type`), its counting by itself
    though it is not its table's id (`identity`), or its database default (`default`); `shown` is what the database
    reflects for the first of them, as a message shows it."""

    table: str
    column: str
    reasons: tuple[FallbackReason, ...]
    shown: str


_DATABASE_NAMES: Final = {
    "sqlite": "SQLite",
    "postgresql": "PostgreSQL",
    "mysql": "MySQL",
    "mariadb": "MariaDB",
    "mssql": "SQL Server",
    "oracle": "Oracle",
    "cockroachdb": "CockroachDB",
}
"""How a message names each database, by dialect name."""


def database_name(dialect: str) -> str:
    """The database `dialect` (a dialect name, `mariadb` for MariaDB) is, as a message names it."""
    return _DATABASE_NAMES.get(dialect, dialect)


def _family(dialect: str) -> tuple[str, ...]:
    """The dialect names a fallback rollback generated on `dialect` runs on: MySQL and MariaDB are one database for
    this (they share their own types, and one server can be reached under either name); PostgreSQL and CockroachDB
    are two (CockroachDB is supported best-effort and does not have all of PostgreSQL's types)."""
    return ("mysql", "mariadb") if dialect in ("mysql", "mariadb") else (dialect,)


def fallback_reason(fallback: RollbackFallback) -> str:
    """Why `fallback`'s column comes back as its database stores it, as a message says it."""
    reason = fallback.reasons[0]
    if reason == "type":
        return f"its type, {fallback.shown}, has no form that works on every database"
    if reason == "identity":
        return "it counts by itself (an identity column) but is not its table's id, and no Bast field does"
    return f"its database default, {fallback.shown}, is not one Bast writes"


def _printable(table: str, column: str) -> str:
    """`table.column` as a message shows it: names come from the database, so their control characters are escaped
    (printed raw, one could recolour or rewrite the terminal)."""
    return f"{table}.{column}".encode("unicode_escape").decode("ascii")


def fallback_warning(fallback: RollbackFallback, dialect: str) -> str:
    """The line `migration:create` prints for `fallback`, generated on `dialect`. A name from the database shows its
    control characters escaped: printed raw, one could recolour or rewrite the terminal."""
    name = database_name(dialect)
    column = _printable(fallback.table, fallback.column)
    return (
        f"WARNING: the rollback of dropping {column} puts it back as {name} stores it ({fallback_reason(fallback)}): "
        f"this revision rolls back only on {name}"
    )


class RollbackDatabaseCheckOp(alembic_ops.MigrateOperation):
    """First in the downgrade of a revision with a `RollbackFallback`: stop, before any change, on a database other
    than `dialect`, the one the revision was generated on, naming both. MySQL and MariaDB count as one database,
    PostgreSQL and CockroachDB as two (see `_family`). Rendered as plain Alembic code
    (`_render_rollback_database_check`): a revision imports nothing from Bast."""

    def __init__(self, dialect: str, fallbacks: list[RollbackFallback]) -> None:
        self.dialect = dialect
        self.fallbacks = fallbacks

    def reverse(self) -> alembic_ops.MigrateOperation:
        # `portable_rollbacks` adds it to a downgrade autogenerate has already made from the upgrade's reverse.
        raise NotImplementedError("a rollback database check has no reverse: only a downgrade has one")

    def to_diff_tuple(self) -> tuple[Any, ...]:
        return ("check_rollback_database", self.dialect)


class RollbackFallbackNoteOp(alembic_ops.MigrateOperation):
    """A comment, right above the downgrade's line that puts back `columns` of `table`, saying they come back as the
    database `dialect` stores them, so that line rolls back only there."""

    def __init__(self, table: str, columns: list[str], dialect: str) -> None:
        self.table = table
        self.columns = columns
        self.dialect = dialect

    def reverse(self) -> alembic_ops.MigrateOperation:
        raise NotImplementedError("a rollback fallback note has no reverse: only a downgrade has one")

    def to_diff_tuple(self) -> tuple[Any, ...]:
        return ("note_rollback_fallback", self.table, tuple(self.columns))


def _comment(line: str) -> str:
    return "# " + line.encode("unicode_escape").decode("ascii")


@renderers.dispatch_for(RollbackDatabaseCheckOp)
def _render_rollback_database_check(autogen_context: Any, op: RollbackDatabaseCheckOp) -> list[str]:
    # As `_render_public_id_repeats_check`: no indentation here, Mako's printer indents after a line ending in `:`.
    autogen_context.imports.add("from alembic.util import CommandError")
    name = database_name(op.dialect)
    message = (
        f"This rollback was generated on {name} and puts back columns as {name} stores them, so it runs only there."
        " This database is "
    )
    return [
        _comment(f"Bast: this rollback puts back columns as {name} stores them, so it runs only on {name}:"),
        *(_comment(f"  {fallback.table}.{fallback.column}: {fallback_reason(fallback)}") for fallback in op.fallbacks),
        "bast_database = op.get_context().dialect.name",
        f"if bast_database not in {_family(op.dialect)!r}:",
        f"raise CommandError({message!r} + {_DATABASE_NAMES!r}.get(bast_database, bast_database) + '.')",
        "",
        "",
    ]


@renderers.dispatch_for(RollbackFallbackNoteOp)
def _render_rollback_fallback_note(autogen_context: Any, op: RollbackFallbackNoteOp) -> list[str]:
    name = database_name(op.dialect)
    columns = ", ".join(f"{op.table}.{column}" for column in op.columns)
    verb = "comes" if len(op.columns) == 1 else "come"
    return [_comment(f"Bast: {columns} {verb} back as {name} stores it: this rolls back only on {name}")]


_OWNED_SEQUENCES: Final = """
SELECT DISTINCT owner.relname, attribute.attname
FROM pg_depend AS dependency
JOIN pg_class AS sequence ON sequence.oid = dependency.objid AND sequence.relkind = 'S'
JOIN pg_class AS owner ON owner.oid = dependency.refobjid
JOIN pg_attribute AS attribute ON attribute.attrelid = owner.oid AND attribute.attnum = dependency.refobjsubid
WHERE dependency.classid = 'pg_class'::regclass AND dependency.deptype = 'a'
AND owner.relnamespace = current_schema()::regnamespace
"""
"""Every (table, column) of the current schema that owns a sequence (a serial's, or one `OWNED BY` it)."""


def owned_sequences(connection: Any) -> frozenset[tuple[str, str]]:
    """The columns, as (table, column), that own a sequence on `connection`'s database: dropped with the column, the
    sequence is gone when its rollback puts the column back. PostgreSQL only: elsewhere, none."""
    if connection is None or connection.dialect.name != "postgresql":
        return frozenset()
    return frozenset((str(table), str(column)) for table, column in connection.exec_driver_sql(_OWNED_SEQUENCES))


def portable_rollbacks(
    directives: list[Any],
    *,
    features: frozenset[str],
    public_ids: str | None,
    dialect: str,
    owned_sequences: frozenset[tuple[str, str]] = frozenset(),
) -> list[RollbackFallback]:
    """Give every table and column a revision in `directives` drops, in its downgrade, Bast's own types and
    defaults (see the module docstring), or a portable SQLAlchemy type. `dialect` is the database the revision is
    generated against (`mariadb` for MariaDB); `features` and `public_ids` are the app's. Changes the operations in
    place. A column with no form that works on every database keeps what `dialect` reflects: it is returned, a
    comment goes above its line, and the downgrade starts with a check that stops on any other database. Raises
    `UnportableRollback` naming a column its database read back with no type, or one that counts by itself and is not
    the key, or whose default draws on a sequence it owns (`owned_sequences`, as `owned_sequences()` reads them)."""
    found: list[RollbackFallback] = []
    for script in directives:
        dropped_tables, dropped_columns = _dropped(script.upgrade_ops_list)
        for container in script.downgrade_ops_list:  # one per database in a multi-database project
            fallbacks: list[RollbackFallback] = []
            for siblings, op, table in list(_restores(container.ops, dropped_tables, dropped_columns)):
                if isinstance(op, alembic_ops.CreateTableOp):
                    kept = _portable_table(
                        op, features=features, public_ids=public_ids, dialect=dialect, owned=owned_sequences
                    )
                else:
                    restored = _portable_column(
                        op.column, table, None, public_ids=public_ids, dialect=dialect, owned=owned_sequences
                    )
                    kept = [restored] if restored is not None else []
                if kept:
                    siblings.insert(siblings.index(op), RollbackFallbackNoteOp(table, [k.column for k in kept], dialect))
                    fallbacks.extend(kept)
            if fallbacks:
                container.ops.insert(0, RollbackDatabaseCheckOp(dialect, fallbacks))
                found.extend(fallbacks)
    return found


def _dropped(containers: list[Any]) -> tuple[set[str], set[tuple[str, str]]]:
    tables: set[str] = set()
    columns: set[tuple[str, str]] = set()

    def walk(operations: list[Any]) -> None:
        for op in operations:
            if isinstance(op, alembic_ops.DropTableOp):
                tables.add(op.table_name)
            elif isinstance(op, alembic_ops.DropColumnOp):
                columns.add((op.table_name, op.column_name))
            elif isinstance(op, alembic_ops.OpContainer):
                walk(op.ops)

    for container in containers:
        walk(container.ops)
    return tables, columns


def _restores(
    operations: list[Any], tables: set[str], columns: set[tuple[str, str]]
) -> Iterator[tuple[list[Any], Any, str]]:
    """The downgrade's `create_table` of each dropped table and `add_column` of each dropped column, each with the
    list of operations it is in."""
    for op in operations:
        if isinstance(op, alembic_ops.CreateTableOp) and op.table_name in tables:
            yield operations, op, op.table_name
        elif isinstance(op, alembic_ops.AddColumnOp) and (op.table_name, op.column.name) in columns:
            yield operations, op, op.table_name
        elif isinstance(op, alembic_ops.OpContainer):
            yield from _restores(op.ops, tables, columns)


def _portable_table(
    op: alembic_ops.CreateTableOp,
    *,
    features: frozenset[str],
    public_ids: str | None,
    dialect: str,
    owned: frozenset[tuple[str, str]],
) -> list[RollbackFallback]:
    from bast.models import registry  # here: the registry imports the models, which this module's callers load

    definition = _bast_definition(op.table_name, features, public_ids)
    key: list[str] = []
    kept: list[RollbackFallback] = []
    for item in op.columns:
        if isinstance(item, Column):
            column = cast("Column[Any]", item)
            fallback = _portable_column(
                column, op.table_name, definition, public_ids=public_ids, dialect=dialect, owned=owned
            )
            if fallback is not None:
                kept.append(fallback)
        elif isinstance(item, PrimaryKeyConstraint):
            item.name = conv(registry.NAMING_CONVENTION["pk"] % {"table_name": op.table_name})
            key = [column.name for column in item.columns]
    if key == ["id"]:
        op.kw["sqlite_autoincrement"] = True  # as every Bast model's table: SQLite never hands out a deleted row's id
    return kept


def _bast_definition(table_name: str, features: frozenset[str], public_ids: str | None) -> Table | None:
    """The table of one of Bast's own models named `table_name` that `features` turn off, as Bast builds it with
    the features that turn it on; None for any other table. The model's own state is left as it was."""
    from bast.models import registry  # here: the registry imports the models, which this module's callers load
    from bast.models.base import build_table

    for model in list(registry.models.values()):
        info = model.__bast__
        if info.table_name != table_name or not model.__module__.startswith("bast."):
            continue
        if info.enabled(features):
            return None
        enabling = (features - set(info.excluded_by)) | set(info.requires)
        own = model.__bast__
        model.__bast__ = dataclasses.replace(own, schemas={}, adapters={})  # its caches: `apply_features` clears them
        try:
            model.__bast__.apply_features(frozenset(enabling), public_ids)
            return build_table(model, MetaData(naming_convention=registry.NAMING_CONVENTION))
        finally:
            model.__bast__ = own
    return None


def _portable_column(
    column: Column[Any],
    table: str,
    definition: Table | None,
    *,
    public_ids: str | None,
    dialect: str,
    owned: frozenset[tuple[str, str]] = frozenset(),
) -> RollbackFallback | None:
    """Give `column` (reflected) Bast's type and default, or a portable SQLAlchemy type; or leave what its database
    reflects, and return why."""
    known = definition.c.get(column.name) if definition is not None else None
    if known is not None:
        column.type = known.type
        column.server_default = copy.copy(known.server_default)
        return None
    if isinstance(column.type, types.NullType):
        raise UnportableRollback(
            f"Cannot write the rollback of dropping {_printable(table, column.name)}: the database read it back with no "
            "type (on SQLite, a column declared with none), so no database could be given it back. Drop it in a "
            "revision you write yourself."
        )
    counted = isinstance(column.server_default, Identity) or column.identity is not None
    serial = column.autoincrement is True and not column.primary_key and not counted and column.server_default is None
    if serial or ((table, column.name) in owned and column.server_default is not None):
        # A `serial` or `bigserial` (PostgreSQL), or AUTO_INCREMENT (MySQL, MariaDB), that is not the key: it reads back
        # as an integer marked to count, its sequence gone with it (PostgreSQL), and SQLAlchemy writes AUTO_INCREMENT
        # only on a key. Put back, it would be a plain integer: NOT NULL with no value for the rows already there.
        # Alembic keeps the `nextval(...)` default of a `smallserial`, or of an expression on a sequence the column
        # owns: put back, it would name a sequence dropped with the column. One on a sequence it does not own (still
        # there) falls back with its default.
        raise UnportableRollback(
            f"Cannot write the rollback of dropping {_printable(table, column.name)}: it counts by itself (a serial, "
            "bigserial or AUTO_INCREMENT column that is not its table's key, or one whose default draws on a sequence "
            "it owns), and Bast cannot make a column it puts back count again: its sequence is dropped with it, and "
            "AUTO_INCREMENT goes only on a key. Write that drop by hand, in a revision of your own with the downgrade "
            "your database needs."
        )
    reflected = column.type
    found = _bast_type(column, public_ids=public_ids, dialect=dialect)
    if found is None:
        found = _portable_generic(reflected, dialect)
    if found is None:
        return _fallback(column, table, reflected, dialect, "type", _shown(repr(reflected)))
    if isinstance(column.server_default, Identity) or column.identity is not None:
        # SQL Server reflects an id's counting as an `Identity`, which SQLAlchemy keeps as its database default too.
        if not (column.primary_key and found is ID_TYPE):
            return _fallback(column, table, reflected, dialect, "identity", "")
        column.type = found
        column.server_default = None
        column.identity = None
        column.autoincrement = True  # Bast's own counting for an id, on every database
        return None
    if column.server_default is not None:
        try:
            default = _bast_default(column, found)
        except _NotBastDefault as exc:
            return _fallback(column, table, reflected, dialect, "default", _shown(exc.sql))
        column.server_default = default
    column.type = found
    return None


def _fallback(
    column: Column[Any], table: str, reflected: TypeEngine[Any], dialect: str, reason: FallbackReason, shown: str
) -> RollbackFallback:
    """Leave `column` as its database reflects it, the whole of it: its type with its default and counting (MySQL's
    `DEFAULT CURRENT_TIMESTAMP ON UPDATE ...` fits its own DATETIME, not Bast's), and say why."""
    column.type = _not_created_again(reflected, dialect)
    _keep_reflected_default(column, dialect)
    return RollbackFallback(table, column.name, (reason,), shown)


def _not_created_again(reflected: TypeEngine[Any], dialect: str) -> TypeEngine[Any]:
    """`reflected`, but a PostgreSQL (or CockroachDB) enum, alone or in an array, is not created again: the type
    stays in the database when the column using it is dropped."""
    if dialect not in ("postgresql", "cockroachdb"):
        return reflected
    if isinstance(reflected, types.Enum) and reflected.name:
        schema: str | None = getattr(reflected, "schema", None)  # SQLAlchemy types it partly unknown
        return postgresql.ENUM(*reflected.enums, name=reflected.name, schema=schema, create_type=False)
    if isinstance(reflected, types.ARRAY):
        array = cast("types.ARRAY[Any]", reflected)
        own: TypeEngine[Any] = array.item_type
        item = _not_created_again(own, dialect)
        if item is not own:
            restored = copy.copy(array)
            restored.item_type = item
            return cast("TypeEngine[Any]", restored)
    return cast("TypeEngine[Any]", reflected)  # as it came (pyright narrows it to the types tested above)


_SQLITE_WORD: Final = re.compile(r'[^\W\d]\w*|"(?:[^"]|"")*"')
"""A SQLite default of one word (`abc`) or one double-quoted token (`"abc"`): a string to SQLite, unless the word
is one of `_SQLITE_KEYWORDS`. A word starts with a letter of any script (`abc`, `été`) or `_`; a number (`1`,
`0x10`) is no word: it stays a number. In parentheses it is an expression, which SQLite refuses as not constant."""
_SQLITE_KEYWORDS: Final = frozenset({"CURRENT_TIME", "CURRENT_DATE", "CURRENT_TIMESTAMP", "NULL", "TRUE", "FALSE"})
"""The words a SQLite default may be that are no string."""
_LONE_COLON: Final = re.compile(r"(?<!:):(?!:)")
"""A colon that `sa.text` would read as the start of a bind parameter (`':id'`), or whose backslash before it
(`'a\\:b'`) it would drop: not half of a cast's `::`."""


def _wrapped_whole(sql: str) -> bool:
    """Whether `sql` is one parenthesized whole (`('a' || 'b')`): its first `(` closes at its last `)`. Not
    `('a') || ('b')`, which only starts and ends with one. Parentheses inside quotes are text, not nesting."""
    if not sql.startswith("(") or not sql.endswith(")"):
        return False
    depth = 0
    quote = ""
    for index, character in enumerate(sql):
        if quote:
            quote = "" if character == quote else quote  # a doubled quote closes and reopens: the same
        elif character in "'\"":
            quote = character
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                return index == len(sql) - 1
    return False


def _keep_reflected_default(column: Column[Any], dialect: str) -> None:
    """Leave `column`'s reflected database default as its database writes it. Its lone colons are escaped, else
    `sa.text` would read `:id` as a parameter and write NULL there. On SQLite an expression default is written in
    parentheses (`('a' || 'b')`), and one word or double-quoted token (`abc`, a string to SQLite) without: Alembic
    reads that back in parentheses too, where SQLite refuses it as not constant."""
    default = column.server_default
    if not isinstance(default, DefaultClause) or not hasattr(default.arg, "text"):
        return
    sql = str(getattr(default.arg, "text")).strip()
    written = sql
    if dialect == "sqlite":
        # Alembic reads back in parentheses every SQLite default but a literal; a column built otherwise may not be.
        wrapped = _wrapped_whole(sql)
        word = _SQLITE_WORD.fullmatch(sql[1:-1] if wrapped else sql)
        if word and word.group(0).upper() not in _SQLITE_KEYWORDS:
            token = word.group(0)
            string = token[1:-1].replace('""', '"') if token.startswith('"') else token
            column.server_default = DefaultClause(string)  # written `DEFAULT 'abc'`: the same string to SQLite
            return
        if not (_QUOTED.fullmatch(sql) or _NUMBER.fullmatch(sql) or wrapped or word):
            written = f"({sql})"
    # Twice: Alembic compiles the default (one escape gone), and the revision's `sa.text` reads what is left. Each
    # also drops one backslash already before a colon, so one there comes through as itself.
    written = _LONE_COLON.sub(r"\\\\:", written)
    if written != sql:
        column.server_default = DefaultClause(text(written))


_PORTABLE_GENERICS: Final = (Integer(), SmallInteger(), types.LargeBinary())
"""SQLAlchemy's own types that work on every database, for a column no Bast field is stored as: each is used only
where the database the revision is generated on writes it back as the very type it reflected."""
_DISPLAY_WIDTH: Final = re.compile(r"^(\w+)\(\d+\)$")
"""An integer's display width (MySQL and MariaDB's `INTEGER(11)`), which changes nothing it stores."""


def _portable_generic(reflected: TypeEngine[Any], dialect: str) -> TypeEngine[Any] | None:
    """The portable SQLAlchemy type `dialect` writes as `reflected`, or None."""
    from sqlalchemy.engine import make_url

    try:
        target = make_url(f"{dialect}://").get_dialect()()  # its default driver's dialect; the driver is not imported
    except Exception:  # noqa: BLE001 - a dialect SQLAlchemy cannot load (Oracle without its driver): nothing to compare
        return None
    if dialect == "mssql":
        # As on every SQL Server Bast supports (2017 and later), once connected: `LargeBinary` is VARBINARY(max), not IMAGE.
        target.deprecate_large_types = True  # pyright: ignore[reportAttributeAccessIssue]

    def written(type_: TypeEngine[Any]) -> str | None:
        try:
            sql = type_.compile(dialect=target)
        except CompileError:
            return None
        return _DISPLAY_WIDTH.sub(r"\1", sql) if isinstance(type_, Integer) else sql

    sql = written(reflected)
    return next((generic for generic in _PORTABLE_GENERICS if sql is not None and written(generic) == sql), None)


def _bast_type(column: Column[Any], *, public_ids: str | None, dialect: str) -> TypeEngine[Any] | None:
    """The Bast type stored the way `column` (reflected) is, or None when no Bast field is stored that way."""
    reflected = column.type
    if _is_boolean_storage(reflected):  # before the integers: MySQL's boolean is a TINYINT(1)
        return Boolean()
    if isinstance(reflected, types.JSON):
        return JSON().with_variant(JSONB(), "postgresql")
    if isinstance(reflected, types.Uuid | postgresql.UUID) and not isinstance(reflected, mssql.UNIQUEIDENTIFIER):
        return PortableUUID()
    if isinstance(reflected, DateTime):
        return UTCDateTime()
    if isinstance(reflected, Date):
        return Date()
    if isinstance(reflected, Float):  # before Numeric, which it extends
        return Float()
    if isinstance(reflected, Numeric) and not isinstance(reflected, Integer):
        return None if reflected.precision is None else Numeric(reflected.precision, reflected.scale, asdecimal=True)
    if isinstance(reflected, Integer):
        sqlite_id = dialect == "sqlite" and not isinstance(reflected, BigInteger | SmallInteger)
        if column.primary_key or column.foreign_keys or sqlite_id:
            return ID_TYPE  # an id, or a reference to one: BIGINT, INTEGER on SQLite (its rowid)
        return BigInteger() if isinstance(reflected, BigInteger) else None
    if isinstance(reflected, types.Enum):
        return None  # a native enum: Bast's `Literal` is a string, and the enum's values would be lost
    if isinstance(reflected, String):
        if _is_unbounded_text(reflected):
            return _portable_string(None)
        if reflected.length == UUID_TEXT_LENGTH and public_ids is not None and column.name == public_ids:
            return PortableUUID()
        return _portable_string(reflected.length, exact=_is_keyed(column))
    return None


def _is_keyed(column: Column[Any]) -> bool:
    """Whether `column` is in a key or an index of its (reflected) table: Bast gives such a string the collation
    that compares exactly."""
    table = column.table if isinstance(getattr(column, "table", None), Table) else None
    if table is None:
        return False
    keyed = [constraint for constraint in table.constraints if isinstance(constraint, ColumnCollectionConstraint)]
    return any(column.name in key.columns for key in [*keyed, *table.indexes])


def _shown(sql: str, limit: int = 60) -> str:
    """A reflected default as an error message shows it: quoted, and cut short (the message lands in CI logs)."""
    return repr(sql if len(sql) <= limit else sql[:limit] + "...")


class _NotBastDefault(Exception):
    """A reflected database default Bast does not write (`sql`, as reflected, cast and parentheses removed)."""

    def __init__(self, sql: str) -> None:
        super().__init__(sql)
        self.sql = sql


def _bast_default(column: Column[Any], found: TypeEngine[Any]) -> DefaultClause | None:
    """`column`'s reflected database default, as Bast writes it: `server_utc_now()` for a timestamp's current time,
    else the literal's plain text (`'0'` and PostgreSQL's `false` both "0"); None for `DEFAULT NULL`. Text and JSON
    get no literal default: MySQL and MariaDB refuse one (error 1101), and Bast never writes one there; nor does a
    binary column (MySQL and MariaDB refuse one on a BLOB, and its text is no bytes on another database). Raises
    `_NotBastDefault` for any other."""
    default = column.server_default
    sql = str(getattr(getattr(default, "arg", None), "text", getattr(default, "arg", ""))).strip()
    while sql.startswith("(") and sql.endswith(")"):
        sql = sql[1:-1].strip()
    if isinstance(found, UTCDateTime) and sql.lower() in _UTC_NOW_SPELLINGS:
        return DefaultClause(server_utc_now())
    sql = _CAST.sub("", sql).strip()
    while sql.startswith("(") and sql.endswith(")"):
        sql = sql[1:-1].strip()
    if sql.upper() == "NULL":
        return None
    value: str | None = None
    if isinstance(found, types.JSON | types.LargeBinary) or _is_unbounded_text(found):
        pass  # refused below: MySQL and MariaDB refuse a literal default on BLOB too, and bytes are no text
    elif quoted := _QUOTED.fullmatch(sql):
        literal = quoted.group(1).replace("''", "'")
        # Alembic writes a string default without one leading and one trailing quote: such a value would lose its own.
        if not (literal.startswith("'") or literal.endswith("'")):
            value = literal
    elif _NUMBER.fullmatch(sql):
        value = sql
    elif sql.lower() in ("true", "false"):
        value = "1" if sql.lower() == "true" else "0"
    if value is None:
        raise _NotBastDefault(sql)
    return DefaultClause(value)
