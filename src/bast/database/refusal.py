"""The value-free summary of a database refusal (`bast.errors.DatabaseRefusal`).

An error Bast raises in place of a database refusal is raised outside the `except` block, so it chains nothing:
SQLAlchemy's error holds every bound value of the statement (`.params`), and the driver's error can quote the
conflicting key (PostgreSQL's detail, MySQL's "Duplicate entry"). What operators need travels as the summary
instead: SQLAlchemy's class, the driver's code, and the constraint where the driver names it apart from values.
"""

import re
from typing import Final, TypeGuard

from sqlalchemy.exc import DataError, DBAPIError, IntegrityError, OperationalError, StatementError

from bast.errors import DatabaseRefusal, InvalidInput

_SQLITE_CONSTRAINT: Final = re.compile(r"(?:UNIQUE|NOT NULL|CHECK) constraint failed: ([\w.]+(?:, [\w.]+)*)")
"""SQLite's constraint message names the columns (or a CHECK constraint's name), never a value. An unnamed
CHECK constraint is named by its expression, which this does not match: that one is left out."""

_SQLSTATE: Final = re.compile(r"[0-9A-Z]{5}")

_NAME: Final = re.compile(r"[\w.$]{1,128}")
"""A code or constraint name kept: identifier characters only, so nothing else ever rides along in it."""


MYSQL_CHECK_VIOLATED: Final = 3819
MARIADB_CONSTRAINT_FAILED: Final = 4025
"""A row that breaks a CHECK constraint, as MySQL and MariaDB number it. Their drivers raise it as an
`OperationalError` (it is in neither driver's integrity list), not the `IntegrityError` every other database gives."""


def is_constraint_refusal(exc: BaseException) -> TypeGuard[DBAPIError]:
    """Whether `exc` is the database refusing a row: a unique, foreign-key, not-null or CHECK constraint
    (`IntegrityError`, and MySQL's and MariaDB's CHECK `OperationalError`)."""
    if isinstance(exc, IntegrityError):
        return True
    if not isinstance(exc, OperationalError):
        return False
    args = getattr(exc.orig, "args", ())
    return bool(args) and args[0] in (MYSQL_CHECK_VIOLATED, MARIADB_CONSTRAINT_FAILED)


def is_refused_value(exc: BaseException) -> TypeGuard[DBAPIError]:
    """Whether `exc` is the database refusing a row or a value: `is_constraint_refusal`, or a `DataError` (a value
    the column cannot hold)."""
    return isinstance(exc, DataError) or is_constraint_refusal(exc)


def refusal_of(exc: StatementError) -> DatabaseRefusal:
    """The summary of `exc`: its class, the driver's code and the constraint's name, never a value."""
    orig = exc.orig if isinstance(exc, DBAPIError) else None
    if orig is None:
        return DatabaseRefusal(type(exc).__name__)
    return DatabaseRefusal(type(exc).__name__, _code(orig), _constraint(orig))


def refused_input(message: str, refusal: DatabaseRefusal) -> InvalidInput:
    """InvalidInput saying `message`, carrying `refusal` as its `database`. Raise it outside the `except` block
    that caught the database's error, so that error is not its `__context__`."""
    error = InvalidInput(message)
    error.database = refusal
    return error


def _code(orig: BaseException) -> str | None:
    for attribute in ("sqlstate", "pgcode", "sqlite_errorname"):  # PostgreSQL (asyncpg, psycopg), SQLite
        code = _plain(getattr(orig, attribute, None))
        if code is not None:
            return code
    args = getattr(orig, "args", ())
    if args and isinstance(args[0], int) and not isinstance(args[0], bool):  # MySQL: the error number
        return str(args[0])
    if len(args) > 1 and isinstance(args[0], str) and _SQLSTATE.fullmatch(args[0]):  # SQL Server (pyodbc)
        return args[0]
    return None


def _constraint(orig: BaseException) -> str | None:
    driver = getattr(orig, "orig", None)  # asyncpg: SQLAlchemy's adapted error wraps asyncpg's own
    for source in (driver, orig):
        name = _plain(getattr(source, "constraint_name", None))  # asyncpg
        if name is None:
            name = _plain(getattr(getattr(source, "diag", None), "constraint_name", None))  # psycopg
        if name is not None:
            return name
    if getattr(orig, "sqlite_errorname", None) is not None:
        args = getattr(orig, "args", ())
        found = _SQLITE_CONSTRAINT.fullmatch(args[0]) if args and isinstance(args[0], str) else None
        if found is not None and len(found.group(1)) <= 256:
            return found.group(1)
    return None


def _plain(value: object) -> str | None:
    return value if isinstance(value, str) and _NAME.fullmatch(value) else None
