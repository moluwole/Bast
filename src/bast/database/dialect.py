"""The one place Bast's core branches on the database dialect for SQL it builds itself.

`dialect_name(bind)` reads the name from the live session, connection or engine (never from a
configured URL string), and `nulls_last(clause, name)` gives the ORDER BY keys that sort nulls
after every value, in either direction, on every supported database:

- PostgreSQL, SQLite and Oracle: the native `<clause> NULLS LAST` (one key; on Postgres an index
  declared with the same ordering can still serve it).
- MySQL, MariaDB, SQL Server, and any other dialect: `CASE WHEN col IS NULL THEN 1 ELSE 0 END`
  first, then `<clause>` (two keys). These databases have no `NULLS LAST` and sort nulls first.

Both forms define the same order: a null rank (non-null before null) first, then the value in the
requested direction. The keyset cursor in `bast.models.query` compares in exactly that order.
"""

from typing import Any, Final

from sqlalchemy import ColumnElement, UnaryExpression, case
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.orm import Session

NATIVE_NULLS_LAST: Final[frozenset[str]] = frozenset({"postgresql", "sqlite", "oracle"})
"""Dialects whose SQL has `NULLS LAST`; every other dialect gets the portable `CASE` key."""

type Bind = AsyncSession | Session | AsyncConnection | Connection | AsyncEngine | Engine


def dialect_name(bind: Bind) -> str:
    """The dialect name (`postgresql`, `mysql`, `mariadb`, `mssql`, `sqlite`, ...) of what `bind` runs on."""
    if isinstance(bind, AsyncSession | Session):
        return bind.get_bind().dialect.name
    return bind.dialect.name


def nulls_last(column: ColumnElement[Any], dialect: str) -> tuple[ColumnElement[Any], ...]:
    """ORDER BY keys for `column` (a column, or its `.asc()` / `.desc()`) with nulls after every value."""
    if dialect in NATIVE_NULLS_LAST:
        return (column.nulls_last(),)
    value = column.element if isinstance(column, UnaryExpression) else column
    return (case((value.is_(None), 1), else_=0), column)
