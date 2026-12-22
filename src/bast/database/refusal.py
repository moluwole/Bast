"""The value-free summary of a database refusal (`bast.errors.DatabaseRefusal`).

An error Bast raises in place of a database refusal is raised outside the `except` block, so it chains nothing:
SQLAlchemy's error holds every bound value of the statement (`.params`), and the driver's error can quote the
conflicting key (PostgreSQL's detail, MySQL's "Duplicate entry"). What operators need travels as the summary
instead: SQLAlchemy's class, the driver's code, and the constraint where the driver names it apart from values.
"""

import re
from collections.abc import Callable, Iterable
from typing import Final, TypeGuard

from sqlalchemy.exc import DataError, DBAPIError, IntegrityError, OperationalError, StatementError

from bast.errors import DatabaseRefusal, InvalidInput

_SQLITE_CONSTRAINT: Final = re.compile(r"(?:UNIQUE|NOT NULL|CHECK) constraint failed: ([\w.]+(?:, [\w.]+)*)")
"""SQLite's constraint message names the columns (or a CHECK constraint's name), never a value. An unnamed
CHECK constraint is named by its expression, which this does not match: that one is left out."""

_MYSQL_DUPLICATE_KEY: Final = re.compile(r"for key '([\w.$]{1,128})'\Z")
"""MySQL's and MariaDB's duplicate-key message (error 1062) ends with the key's name, after the duplicate value:
only that last part is read (anchored at the end), so the value never is."""

_SQLSERVER_DUPLICATE_KEY: Final = re.compile(
    r"(?:\[[^\]'\[]{1,100}\]\s*){1,6}"
    r"Cannot insert duplicate key row in object '[\w.$\[\]]{1,300}' with unique index '([\w.$]{1,128})'\."
)
"""SQL Server's duplicate-index message (2601, SQLSTATE 23000), matched from its start: the driver's bracketed
prefix, then the fixed words and the index name, all before the duplicate value. Anchored there (`match`), a value
that spells out the same words, in this message or any other, is never read."""

MYSQL_DUPLICATE_ENTRY: Final = 1062
SQLSERVER_INTEGRITY: Final = "23000"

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


_NAMED: Final[dict[str, Callable[[], InvalidInput | None]]] = {}

UNIQUE_VIOLATION_CODES: Final = frozenset({"23505", "SQLITE_CONSTRAINT_UNIQUE", str(1062), "23000"})
"""The driver codes of a duplicate key: PostgreSQL's SQLSTATE, SQLite's result code, MySQL's and MariaDB's error
number, and SQL Server's SQLSTATE (whose constraint is named only for a duplicate key, `_SQLSERVER_DUPLICATE_KEY`)."""


def name_refusal(constraints: Iterable[str], answer: Callable[[], InvalidInput | None]) -> None:
    """Answer a duplicate key on any of `constraints` (as `refusal_of` names them on each database) with `answer()`
    in place of the generic message, when it returns an error (None: the generic one). Only a duplicate key
    (`UNIQUE_VIOLATION_CODES`): SQLite names a NOT NULL failure by its column, as it names a one-column unique key.
    For Bast's own constraints (`bast.organizations.models.ONE_OWNER_INDEX`)."""
    for constraint in constraints:
        _NAMED[constraint] = answer


def refused_input(message: str, refusal: DatabaseRefusal) -> InvalidInput:
    """InvalidInput saying `message` (or the named answer for its constraint, `name_refusal`), carrying `refusal` as
    its `database`. Raise it outside the `except` block that caught the database's error, so that error is not its
    `__context__`."""
    named = (
        _NAMED.get(refusal.constraint)
        if refusal.constraint is not None and refusal.code in UNIQUE_VIOLATION_CODES
        else None
    )
    error = (named() if named is not None else None) or InvalidInput(message)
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
    args = getattr(orig, "args", ())
    if getattr(orig, "sqlite_errorname", None) is not None:
        found = _SQLITE_CONSTRAINT.fullmatch(args[0]) if args and isinstance(args[0], str) else None
        if found is not None and len(found.group(1)) <= 256:
            return found.group(1)
        return None
    if len(args) < 2 or not isinstance(args[1], str):
        return None
    if isinstance(args[0], int):  # MySQL, MariaDB: (error number, message); only a duplicate key names one
        found = _MYSQL_DUPLICATE_KEY.search(args[1]) if args[0] == MYSQL_DUPLICATE_ENTRY else None
        return None if found is None else found.group(1)
    if args[0] == SQLSERVER_INTEGRITY:  # SQL Server (pyodbc): (sqlstate, message)
        found = _SQLSERVER_DUPLICATE_KEY.match(args[1])
        return None if found is None else found.group(1)
    return None


def _plain(value: object) -> str | None:
    return value if isinstance(value, str) and _NAME.fullmatch(value) else None
