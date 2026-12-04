"""Alembic hooks shared by the migration environment and `organizations:backfill`.

`render_item` writes Bast's column types as plain SQLAlchemy ones, so migrations do not depend on
Bast internals. `compare_type` stops autogenerate reporting the same column as changed just because
a database reflects it under another name (MySQL's `TINYINT(1)` for a boolean, `LONGTEXT` for text).
"""

from typing import Any, Literal, cast

from alembic.operations import ops as alembic_ops
from sqlalchemy import Boolean, DateTime, Text, types
from sqlalchemy.dialects import mssql, mysql, oracle, postgresql

from bast.models.fields import UTCDateTime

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


def render_item(type_: str, obj: Any, autogen_context: Any) -> str | Literal[False]:
    """`UTCDateTime` as `DateTime(timezone=True)` plus its MySQL/MariaDB, SQL Server and Oracle variants."""
    if type_ == "type" and isinstance(obj, UTCDateTime):
        autogen_context.imports.update(_UTC_DATETIME_IMPORTS)
        return _UTC_DATETIME_CODE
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
    return None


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


def drop_tables_whole(script: Any) -> None:
    """Remove a revision's `drop_index` operations on tables the same revision drops.

    Alembic writes them before each `drop_table` (the reverse of creating a table, then its indexes).
    Dropping the table drops its indexes on every database, and MySQL and MariaDB refuse to drop an
    index a foreign key still needs (error 1553), so an initial migration could not be rolled back there.
    `script` is the `MigrationScript` Alembic hands `process_revision_directives`; it is changed in place.
    """
    for container in (*script.upgrade_ops_list, *script.downgrade_ops_list):
        container.ops = _without_index_drops_of_dropped_tables(container.ops)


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
