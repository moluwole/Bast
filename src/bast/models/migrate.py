"""Alembic hooks shared by the migration environment and `organizations:backfill`.

`render_item` writes Bast's column types as plain SQLAlchemy ones, so migrations do not depend on
Bast internals. `compare_type` stops autogenerate reporting the same column as changed just because
a database reflects it under another name (MySQL's `TINYINT(1)` for a boolean, `LONGTEXT` for text).
"""

from typing import Any, Literal

from sqlalchemy import Boolean, DateTime, Text, types
from sqlalchemy.dialects import mssql, mysql, oracle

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

    Never `True`: real differences (a changed length, an integer where text belongs, a timestamp
    that lost its microseconds) are left to Alembic's own comparison.
    """
    if isinstance(metadata_type, Boolean) and _is_boolean_storage(inspected_type):
        return False
    if _is_unbounded_text(metadata_type) and _is_unbounded_text(inspected_type):
        return False
    if isinstance(metadata_type, UTCDateTime) and _is_microsecond_datetime(inspected_type, _dialect_name(context)):
        return False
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


def _is_microsecond_datetime(reflected: Any, dialect_name: str | None) -> bool:
    """Whether the database's datetime keeps microseconds, as `UTCDateTime` needs."""
    if isinstance(reflected, mysql.DATETIME):
        return reflected.fsp == 6
    if isinstance(reflected, mssql.DATETIME2):
        return reflected.precision == 6  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if isinstance(reflected, mysql.TIMESTAMP | mssql.DATETIMEOFFSET | mssql.SMALLDATETIME | oracle.DATE):
        return False
    if dialect_name == "mssql":
        return False  # a plain SQL Server DATETIME rounds to 3 ms
    return isinstance(reflected, DateTime)
