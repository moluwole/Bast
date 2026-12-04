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

`require_server_settings(name, dbapi_connection)` refuses SQL Server without read committed snapshot isolation
(run once, when the engine first connects), and `lock_timeout_statements(name, seconds)` bounds lock waits
(`DATABASE_LOCK_TIMEOUT`).

Both `nulls_last` forms define the same order: a null rank (non-null before null) first, then the value in the
requested direction. The keyset cursor in `bast.models.query` compares in exactly that order.
"""

import math
from typing import Any, Final, cast

from sqlalchemy import ColumnElement, Integer, Select, Table, UnaryExpression, case, literal_column
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.sql import operators

from bast._dialects import MYSQL_FAMILY, NAIVE_UTC, NON_TRANSACTIONAL_DDL
from bast.errors import ConfigurationError

NATIVE_NULLS_LAST: Final[frozenset[str]] = frozenset({"postgresql", "sqlite", "oracle"})
"""Dialects whose SQL has `NULLS LAST`; every other dialect gets the portable `CASE` key."""

DDL_WARNING: Final = (
    "WARNING: {dialect} commits each DDL statement: if this migration fails part-way, the tables are left "
    "half-migrated and Alembic cannot roll them back. Back up the database first."
)
"""The text of `ddl_warning`, with `{dialect}` for the database's name."""

SQLSERVER_LOCK_HINT: Final = "WITH (UPDLOCK, ROWLOCK)"
"""SQL Server's row lock, as a table hint: it has no FOR UPDATE, and SQLAlchemy renders nothing for it."""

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
    return DDL_WARNING.format(dialect=dialect)


def for_update(statement: Select[Any], table: Table) -> Select[Any]:
    """`statement` reading `table`, with its rows locked until the transaction ends: `FOR UPDATE` on
    PostgreSQL, MySQL, MariaDB and Oracle; the table hint `SQLSERVER_LOCK_HINT` on SQL Server; SQLite has no
    row locks and ignores both."""
    return statement.with_for_update().with_hint(table, SQLSERVER_LOCK_HINT, dialect_name="mssql")


def like_contains(text: str) -> str:
    """A LIKE pattern (with `ESCAPE LIKE_ESCAPE`) matching any value that contains `text` literally."""
    for special in _LIKE_SPECIAL:
        text = text.replace(special, LIKE_ESCAPE + special)
    return f"%{text}%"



RCSI_QUERY: Final = "SELECT is_read_committed_snapshot_on, DB_NAME() FROM sys.databases WHERE name = DB_NAME()"
"""Whether the connected SQL Server database has read committed snapshot isolation on, and its name.
SQL Server always shows a login the row of the database it is connected to."""

_RCSI_REQUIRED: Final = (
    "SQL Server database {name} has READ_COMMITTED_SNAPSHOT off; Bast requires it on (read committed "
    "snapshot isolation: without it a read waits on another transaction's uncommitted write, and a "
    "request can wait on itself). Turn it on (needs exclusive access; open transactions are rolled back):\n"
    "    ALTER DATABASE [{quoted}] SET READ_COMMITTED_SNAPSHOT ON WITH ROLLBACK IMMEDIATE"
)


def require_server_settings(dialect_name: str, dbapi_connection: Any) -> None:
    """Refuse a database whose settings Bast cannot run on: SQL Server without read committed snapshot
    isolation (RCSI), with the command that turns it on. Every other dialect runs no query.

    `dbapi_connection` is the driver's connection (the engine's first-connect event passes it)."""
    if dialect_name != "mssql":
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(RCSI_QUERY)
        row = cursor.fetchone()
    finally:
        cursor.close()
    if row is None:  # not expected: the connected database's own row is always visible
        raise ConfigurationError("Could not read READ_COMMITTED_SNAPSHOT for this SQL Server database; Bast requires it on")
    on, name = row
    if not on:
        raise ConfigurationError(_RCSI_REQUIRED.format(name=name, quoted=str(name).replace("]", "]]")))


def lock_timeout_statements(dialect_name: str, seconds: float) -> list[str]:
    """The statements that make a new connection wait at most `seconds` for a lock (`DATABASE_LOCK_TIMEOUT`).

    MySQL and MariaDB count whole seconds (rounded up, at least 1); a dialect not listed gets none."""
    ms = max(1, round(seconds * 1000))  # never 0: that means no limit on Postgres and SQLite
    if dialect_name == "postgresql":
        return [f"SET lock_timeout = {ms}"]
    if dialect_name == "mssql":
        return [f"SET LOCK_TIMEOUT {ms}"]
    if dialect_name in MYSQL_FAMILY:
        return [f"SET SESSION innodb_lock_wait_timeout = {max(1, math.ceil(seconds))}"]
    if dialect_name == "sqlite":
        return [f"PRAGMA busy_timeout = {ms}"]
    return []
