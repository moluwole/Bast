"""The one place Bast's core branches on the database dialect for SQL it builds itself.

Public (for an app's own queries): `dialect_name`, `nulls_last`, `like_contains` and `for_update`.
Everything else here (underscored) is framework-internal and may change without notice.

- `dialect_name(bind)` reads the name from the live session, connection or engine (never from a
  configured URL string).
- `nulls_last(clause, name)` gives the ORDER BY keys that sort nulls after every value, in either
  direction, on every supported database. PostgreSQL, SQLite and Oracle: the native `<clause> NULLS LAST`
  (one key; on Postgres an index declared with the same ordering can still serve it). MySQL, MariaDB,
  SQL Server, and any other dialect: `CASE WHEN col IS NULL THEN 1 ELSE 0 END` first, then `<clause>`
  (two keys): these databases have no `NULLS LAST` and sort nulls first. Both forms define the same
  order: a null rank (non-null before null) first, then the value in the requested direction. The keyset
  cursor in `bast.models.query` compares in exactly that order.
- `like_contains(text, dialect)` is the LIKE pattern (with `ESCAPE '/'`) for "contains `text`", escaped
  for that database (`[` only on SQL Server).
- `for_update(statement, table)` locks the rows a select reads until the transaction ends, on every
  database that has row locks. A model's rows are locked through its query instead
  (`Model.where(...).for_update()`), which keeps the organization filter and the actor's scopes.

Internal: `_locked` (the row lock with `nowait` or `skip_locked`, for `Query.for_update`), `_sqlite_write_lock`
(SQLite's lock in its place), `_ddl_warning`
(before a migration on a database whose DDL cannot be rolled back), `_ContainsPattern` (binds a value as
`like_contains` for the database the statement
runs on), `_require_server_settings` (SQL Server without read committed snapshot isolation is refused,
once, when the engine first connects), `_lock_timeout_statements` (`DATABASE_LOCK_TIMEOUT`), and the bound on
each statement of a context that asks for one (`open_context(statement_timeout=...)`): `_statement_timeout_sql`
and `_STATEMENT_TIMEOUT_SQL` (PostgreSQL), `_bounded_statement` (MySQL, MariaDB) and `_odbc_timeout` (SQL
Server).
"""

import math
import re
from typing import Any, Final, cast

from sqlalchemy import ColumnElement, Integer, Select, String, Table, UnaryExpression, Update, case, false, literal_column, update
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.sql import operators

from bast._dialects import MYSQL_FAMILY, NON_TRANSACTIONAL_DDL
from bast.errors import ConfigurationError

_NATIVE_NULLS_LAST: Final[frozenset[str]] = frozenset({"postgresql", "sqlite", "oracle"})
"""Dialects whose SQL has `NULLS LAST`; every other dialect gets the portable `CASE` key."""

_DDL_WARNING: Final = (
    "WARNING: {dialect} commits each DDL statement: if this migration fails part-way, the tables are left "
    "half-migrated and Alembic cannot roll them back. Back up the database first."
)
"""The text of `ddl_warning`, with `{dialect}` for the database's name."""

_SQLSERVER_LOCK_HINT: Final = "WITH (UPDLOCK, ROWLOCK)"
"""SQL Server's row lock, as a table hint: it has no FOR UPDATE, and SQLAlchemy renders nothing for it."""

_LIKE_ESCAPE: Final = "/"
"""The escape character of every LIKE pattern Bast builds (`ESCAPE '/'`)."""

_LIKE_SPECIAL: Final = (_LIKE_ESCAPE, "%", "_")
"""Escaped in every pattern: the escape character itself and the standard wildcards."""

_LIKE_SPECIAL_MSSQL: Final = (*_LIKE_SPECIAL, "[")
"""SQL Server's: also `[`, which opens a character class in its LIKE (nowhere else is it special)."""

_DIRECTIONS: Final = (operators.asc_op, operators.desc_op)

type Bind = AsyncSession | Session | AsyncConnection | Connection | AsyncEngine | Engine


def dialect_name(bind: Bind) -> str:
    """The dialect name (`postgresql`, `mysql`, `mariadb`, `mssql`, `sqlite`, ...) of what `bind` runs on."""
    if isinstance(bind, AsyncSession | Session):
        return bind.get_bind().dialect.name
    return bind.dialect.name


def nulls_last(column: ColumnElement[Any], dialect: str) -> tuple[ColumnElement[Any], ...]:
    """ORDER BY keys for `column` (a column, or its `.asc()` / `.desc()`) with nulls after every value."""
    if dialect in _NATIVE_NULLS_LAST:
        return (column.nulls_last(),)
    directed = isinstance(column, UnaryExpression) and column.modifier in _DIRECTIONS
    value = cast(ColumnElement[Any], column.element) if directed else column
    null, present = literal_column("1", Integer), literal_column("0", Integer)
    return (case((value.is_(None), null), else_=present), column)


def _ddl_warning(dialect: str) -> str | None:  # pyright: ignore[reportUnusedFunction]  (bast.models.migrate, bast.cli)
    """The warning for running a migration on `dialect`, or None when its DDL is transactional."""
    if dialect not in NON_TRANSACTIONAL_DDL:
        return None
    return _DDL_WARNING.format(dialect=dialect)


def for_update(statement: Select[Any], table: Table, *, key_share: bool = False) -> Select[Any]:
    """`statement` reading `table`, with its rows locked until the transaction ends: `FOR UPDATE` on
    PostgreSQL, MySQL, MariaDB and Oracle; the table hint `_SQLSERVER_LOCK_HINT` on SQL Server; SQLite has no
    row locks and ignores both. The one place Bast builds a row lock.

    `key_share=True`: on PostgreSQL `FOR NO KEY UPDATE`, which does not block a concurrent insert of a row
    that references the locked one (a foreign key check takes `FOR KEY SHARE`); elsewhere the same lock.

    For a model, `Model.where(...).for_update()` is the way: it keeps the query's scope, and on SQLite takes the
    database's write lock (`bast.models.query`)."""
    return _locked(statement, table, key_share=key_share, nowait=False, skip_locked=False)


def _locked(  # (bast.models.query)
    statement: Select[Any], table: Table, *, key_share: bool, nowait: bool, skip_locked: bool
) -> Select[Any]:
    """`for_update` with `nowait` (fail at once, rather than wait, when a row is locked: `NOWAIT`, SQL Server's
    `NOWAIT` hint) or `skip_locked` (leave locked rows out: `SKIP LOCKED`, SQL Server's `READPAST` hint); at
    most one of them. SQLite renders none of it."""
    hint = _SQLSERVER_LOCK_HINT
    if nowait:
        hint = f"{hint[:-1]}, NOWAIT)"
    elif skip_locked:
        hint = f"{hint[:-1]}, READPAST)"
    locked = statement.with_for_update(key_share=key_share, nowait=nowait, skip_locked=skip_locked)
    return locked.with_hint(table, hint, dialect_name="mssql")


def _sqlite_write_lock(table: Table) -> Update:  # pyright: ignore[reportUnusedFunction]  (bast.models.query)
    """SQLite's stand-in for a row lock, sent before the locked read: an UPDATE of `table` that matches no row.
    It writes nothing, but takes the database's write lock for the transaction, so a second locker (or any
    writer) waits for it, in SQLite's busy wait, until this transaction ends: what a row lock does elsewhere,
    for the whole database."""
    return update(table).where(false()).values({table.c.id: table.c.id})


def like_contains(text: str, dialect: str) -> str:
    """A LIKE pattern (with `ESCAPE _LIKE_ESCAPE`) matching, on `dialect`, any value that contains `text` literally."""
    for special in _LIKE_SPECIAL_MSSQL if dialect == "mssql" else _LIKE_SPECIAL:
        text = text.replace(special, _LIKE_ESCAPE + special)
    return f"%{text}%"


class _ContainsPattern(TypeDecorator[str]):  # pyright: ignore[reportUnusedClass]  (bast.models.query)
    """A bound "contains" value: sent as `like_contains(value, <dialect>)`, so the escaping follows the
    database the statement actually runs on (a query is built before its dialect is known)."""

    impl = String
    cache_ok = True

    def process_bind_param(self, value: str | None, dialect: Dialect) -> str | None:
        return None if value is None else like_contains(value, dialect.name)



_RCSI_QUERY: Final = "SELECT is_read_committed_snapshot_on, DB_NAME() FROM sys.databases WHERE name = DB_NAME()"
"""Whether the connected SQL Server database has read committed snapshot isolation on, and its name.
SQL Server always shows a login the row of the database it is connected to."""

_RCSI_REQUIRED: Final = (
    "SQL Server database {name} has READ_COMMITTED_SNAPSHOT off; Bast requires it on (read committed "
    "snapshot isolation: without it a read waits on another transaction's uncommitted write, and a "
    "request can wait on itself). Turn it on (needs exclusive access; open transactions are rolled back):\n"
    "    ALTER DATABASE [{quoted}] SET READ_COMMITTED_SNAPSHOT ON WITH ROLLBACK IMMEDIATE"
)


def _require_server_settings(dialect_name: str, dbapi_connection: Any) -> None:  # pyright: ignore[reportUnusedFunction]  (bast.database.engine)
    """Refuse a database whose settings Bast cannot run on: SQL Server without read committed snapshot
    isolation (RCSI), with the command that turns it on. Every other dialect runs no query.

    `dbapi_connection` is the driver's connection (the engine's first-connect event passes it)."""
    if dialect_name != "mssql":
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(_RCSI_QUERY)
        row = cursor.fetchone()
    finally:
        cursor.close()
    if row is None:  # not expected: the connected database's own row is always visible
        raise ConfigurationError("Could not read READ_COMMITTED_SNAPSHOT for this SQL Server database; Bast requires it on")
    on, name = row
    if not on:
        raise ConfigurationError(_RCSI_REQUIRED.format(name=name, quoted=str(name).replace("]", "]]")))


def _lock_timeout_statements(dialect_name: str, seconds: float) -> list[str]:  # pyright: ignore[reportUnusedFunction]  (bast.database.engine)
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


def _timeout_ms(seconds: float) -> int:
    return max(1, round(seconds * 1000))  # never 0: that means no limit on every database here


def _statement_timeout_sql(dialect_name: str, seconds: float) -> str | None:  # pyright: ignore[reportUnusedFunction]  (bast.database.session)
    """What a transaction runs first, on PostgreSQL, so that the database stops any one of its statements past
    `seconds` (SQLSTATE 57014). Scoped to the transaction (`SET LOCAL`): nothing to undo on its connection after.
    None elsewhere (MySQL and MariaDB bound each statement, `_bounded_statement`; SQL Server through the driver,
    `_odbc_timeout`; SQLite has none)."""
    if dialect_name == "postgresql":
        return f"SET LOCAL statement_timeout = {_timeout_ms(seconds)}"
    return None


_STATEMENT_TIMEOUT_SQL: Final = re.compile(r"SET LOCAL statement_timeout = [0-9]+")
"""Exactly `_statement_timeout_sql`'s statement (`fullmatch`): Bast's own, never counted as a write. Anything else
that starts the same way (another value's text, a second statement after it) is checked like any statement."""

_SELECT: Final = re.compile(r"\s*SELECT\b", re.IGNORECASE)
_READ: Final = re.compile(r"\s*(SELECT\b|WITH\b|\()", re.IGNORECASE)
"""A read MariaDB's `SET STATEMENT ... FOR` can wrap: a SELECT, a CTE (`WITH ...`) or a parenthesised query."""


def _bounded_statement(statement: str, mariadb: bool, seconds: float) -> str:  # pyright: ignore[reportUnusedFunction]  (bast.database.session)
    """`statement` as sent on MySQL or MariaDB in a context bounded to `seconds` a statement. MariaDB: a read (a
    SELECT, a CTE starting `WITH`, or a parenthesised query) is prefixed `SET STATEMENT max_statement_time=<seconds>
    FOR` (error 1969 past it). MySQL: a statement starting with SELECT gets the `MAX_EXECUTION_TIME(<ms>)`
    optimizer hint (error 3024 past it); MySQL takes the hint only in the top-level SELECT, so a CTE or a
    parenthesised query is sent unbounded (Bast's own reads are plain SELECTs). Anything else (a savepoint) is sent
    as it is. Per statement, so nothing is left on the connection for whoever uses it next."""
    if mariadb:
        if _READ.match(statement) is None:
            return statement
        return f"SET STATEMENT max_statement_time={_timeout_ms(seconds) / 1000:g} FOR {statement}"
    matched = _SELECT.match(statement)
    if matched is None:
        return statement
    return f"SELECT /*+ MAX_EXECUTION_TIME({_timeout_ms(seconds)}) */{statement[matched.end():]}"


def _odbc_timeout(seconds: float) -> int:  # pyright: ignore[reportUnusedFunction]  (bast.database.session)
    """The ODBC query timeout (whole seconds, rounded up, at least 1) for a bound of `seconds` on SQL Server,
    which has no statement timeout of its own: past it the driver cancels the statement on the server."""
    return max(1, math.ceil(seconds))
