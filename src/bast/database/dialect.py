"""The one place Bast's core branches on the database dialect for SQL it builds itself.

`dialect_name(bind)` reads the name from the live session, connection or engine (never from a
configured URL string), and `nulls_last(clause, name)` gives the ORDER BY keys that sort nulls
after every value, in either direction, on every supported database:

- PostgreSQL, SQLite and Oracle: the native `<clause> NULLS LAST` (one key; on Postgres an index
  declared with the same ordering can still serve it).
- MySQL, MariaDB, SQL Server, and any other dialect: `CASE WHEN col IS NULL THEN 1 ELSE 0 END`
  first, then `<clause>` (two keys). These databases have no `NULLS LAST` and sort nulls first.

`ddl_warning(name)` is the warning to show before a migration runs on a database whose DDL cannot be rolled back, and
`stores_naive_utc(name)` says whether timestamps are stored without a time zone (as naive UTC).

`like_contains(text)` is the LIKE pattern for "contains `text`", escaped for every database.

Both `nulls_last` forms define the same order: a null rank (non-null before null) first, then the value in the
requested direction. The keyset cursor in `bast.models.query` compares in exactly that order.
"""

from typing import Any, Final, cast

from sqlalchemy import ColumnElement, Integer, UnaryExpression, case, literal_column
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.sql import operators

NATIVE_NULLS_LAST: Final[frozenset[str]] = frozenset({"postgresql", "sqlite", "oracle"})
"""Dialects whose SQL has `NULLS LAST`; every other dialect gets the portable `CASE` key."""

NON_TRANSACTIONAL_DDL: Final[frozenset[str]] = frozenset({"mysql", "mariadb", "oracle"})
"""Dialects that commit after every DDL statement: a migration that fails half-way cannot be rolled back."""

NAIVE_UTC: Final[frozenset[str]] = frozenset({"mysql", "mariadb", "mssql"})
"""Dialects whose timestamp columns hold naive UTC (`DATETIME(6)`, `DATETIME2(6)`)."""

LIKE_ESCAPE: Final = "/"
"""The escape character of every LIKE pattern Bast builds (`ESCAPE '/'`)."""

_LIKE_SPECIAL: Final = (LIKE_ESCAPE, "%", "_", "[")
"""Escaped in a pattern: the escape character itself, the standard wildcards, and `[`, which opens
a character class in SQL Server's LIKE. Escaping `[` is harmless elsewhere: an escaped character
matches itself on PostgreSQL, SQLite, MySQL and MariaDB."""

_DIRECTIONS: Final = (operators.asc_op, operators.desc_op)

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
    directed = isinstance(column, UnaryExpression) and column.modifier in _DIRECTIONS
    value = cast(ColumnElement[Any], column.element) if directed else column
    null, present = literal_column("1", Integer), literal_column("0", Integer)
    return (case((value.is_(None), null), else_=present), column)


def stores_naive_utc(dialect: str) -> bool:
    """Whether `dialect` stores timestamps as naive UTC, so values written by hand must drop the zone."""
    return dialect in NAIVE_UTC


def ddl_warning(dialect: str) -> str | None:
    """The warning for running a migration on `dialect`, or None when its DDL is transactional."""
    if dialect not in NON_TRANSACTIONAL_DDL:
        return None
    return (
        f"WARNING: {dialect} cannot roll back DDL: if the backfill fails half-way, the tables stay "
        "half-migrated and the migration cannot be undone by Alembic. Back up the database first."
    )


def like_contains(text: str) -> str:
    """A LIKE pattern (with `ESCAPE LIKE_ESCAPE`) matching any value that contains `text` literally."""
    for special in _LIKE_SPECIAL:
        text = text.replace(special, LIKE_ESCAPE + special)
    return f"%{text}%"
