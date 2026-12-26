"""What a refused statement does to its session (17tnw2bwk0q): the transaction is rolled back, and every later use of
it, its commit included, raises `TransactionRolledBack`.

SQLAlchemy does this by itself only when a flush fails. After any other refused statement the transaction is what the
server made of it: PostgreSQL has failed it (and turns its COMMIT into a rollback without an error), the others dropped
only the statement, and at a deadlock MySQL, MariaDB and SQL Server dropped all of it, so the next statement silently
began a new one. Here one rule covers them all, in two steps:

- `note_refusal`, from the `handle_error` listener (`bast.database.session`), marks the transaction the statement ran in:
  the innermost savepoint of the session, else the whole transaction. It runs no SQL there: SQLAlchemy is in the middle
  of its own error handling, and a savepoint may be half closed.
- `guarded`, around the methods of `BastSession` that reach the database, rolls a marked transaction back as soon as the
  statement returns, or at the session's next use when it ran on the session's connection.

A savepoint therefore undoes only itself (`session.begin_nested()`), and the work around it goes on. When the server
refuses the rollback to a savepoint, it has already dropped the whole transaction, so all of it is marked. A savepoint
opened on the connection rather than the session belongs to the code that opened it, which rolls back to it itself:
SQLAlchemy's own is recognised, and one made by hand is announced with `OWN_SAVEPOINT_KEY` in `session.info`."""

from collections.abc import Callable
from functools import wraps
from typing import Any, Final, NoReturn, cast

from sqlalchemy.engine import Connection, ExceptionContext
from sqlalchemy.exc import DBAPIError, PendingRollbackError, StatementError
from sqlalchemy.orm import Session, SessionTransaction
from sqlalchemy.sql.elements import RollbackToSavepointClause

from bast._context import OWN_SAVEPOINT_KEY
from bast.database.refusal import refusal_of
from bast.errors import TransactionRolledBack

_MARKED: Final = "bast_refused_transaction"
"""In `session.info`: the transaction (`SessionTransaction`) a refused statement ran in, until it is rolled back."""

_FIRST: Final = "bast_first_refusal"
"""In `session.info`: the `DatabaseRefusal` that finished the transaction, named on every `TransactionRolledBack`."""


def note_refusal(session: Session, connection: Connection, exception_context: ExceptionContext) -> None:
    """Mark the transaction of `session` in which the database just refused a statement on `connection`."""
    error = exception_context.sqlalchemy_exception
    root = session.get_transaction()
    if root is None or not isinstance(error, DBAPIError):
        return  # refused before it was sent, or cancelled: not the database's refusal
    compiled = getattr(exception_context.execution_context, "compiled", None)
    if compiled is not None and isinstance(compiled.statement, RollbackToSavepointClause):
        session.info[_MARKED] = root
        session.info.setdefault(_FIRST, refusal_of(error))
        return
    current = session.get_nested_transaction()
    if session.info.get(OWN_SAVEPOINT_KEY) or _in_own_savepoint(connection, current):
        return
    session.info.setdefault(_FIRST, refusal_of(error))
    if not session._flushing:  # pyright: ignore[reportPrivateUsage]  # SQLAlchemy rolls a failed flush back itself
        session.info.setdefault(_MARKED, current or root)


def _in_own_savepoint(connection: Connection, current: SessionTransaction | None) -> bool:
    """Whether the innermost savepoint on `connection` was opened there (`connection.begin_nested()`), not by the
    session, whose innermost one is `current`. Reads `SessionTransaction._connections`: SQLAlchemy has no public way to
    ask which savepoint a session transaction holds."""
    innermost = connection.get_nested_transaction()
    if innermost is None:
        return False
    held: dict[Any, Any] = {} if current is None else cast(Any, current)._connections
    return connection not in held or held[connection][1] is not innermost


def forget_ended(session: Session, transaction: SessionTransaction) -> None:
    """`after_transaction_end`: what was noted of a transaction or savepoint ends with it."""
    if not transaction.nested and transaction.parent is not None:
        return  # a flush's own bracket, not a transaction
    if session.info.get(_MARKED) is transaction:
        del session.info[_MARKED]
    if _MARKED not in session.info:
        session.info.pop(_FIRST, None)


def refuse_marked(session: Session) -> None:
    """Raise when a refused statement's transaction has not been rolled back yet: a statement sent on the session's
    connection, and a commit through the transaction itself, reach the database past `guarded`."""
    if _MARKED in session.info:
        _raise_rolled_back(session)


def fail_transaction(session: Session, error: BaseException) -> None:
    """Roll the session's transaction (its innermost savepoint) back and leave it failed by `error`, as SQLAlchemy does
    when a flush fails: every later use of it, its commit included, raises `TransactionRolledBack` until it is rolled
    back. Uses `Session._autobegin_t`, `SessionTransaction._begin` and `rollback(_capture_exception=True)`,
    SQLAlchemy's own flush-failure path (private API, pinned by tests/test_builtin_soft_delete.py and
    tests/database/test_refused_statement.py)."""
    refusal = refusal_of(error) if isinstance(error, StatementError) else getattr(error, "database", None)
    if refusal is not None:
        session.info.setdefault(_FIRST, refusal)
    transaction = session._autobegin_t()._begin()  # pyright: ignore[reportPrivateUsage]
    try:
        raise error
    except BaseException:
        transaction.rollback(_capture_exception=True)


def guarded[F: Callable[..., Any]](method: F) -> F:
    """`method` of the session, refused with `TransactionRolledBack` once its transaction was rolled back, and rolling
    it back when the database refuses the statement it sends."""

    @wraps(method)
    def run(self: Session, *args: Any, **kwargs: Any) -> Any:
        _roll_back_marked(self)
        if self.get_transaction() is not None and not self.is_active:
            _raise_rolled_back(self)
        try:
            return method(self, *args, **kwargs)
        except PendingRollbackError:  # a lost connection, or a transaction that failed inside `method`
            pass
        except DBAPIError:
            _roll_back_marked(self)
            raise
        _raise_rolled_back(self)

    return cast(F, run)


def _roll_back_marked(session: Session) -> None:
    """Roll back the transaction a refused statement ran in, once the session is in it (a marked transaction waits for
    the savepoints inside it to end)."""
    marked = session.info.get(_MARKED)
    if marked is None or session._flushing:  # pyright: ignore[reportPrivateUsage]
        return
    if marked is not (session.get_nested_transaction() or session.get_transaction()):
        return
    del session.info[_MARKED]
    if not session.is_active:
        return  # rolled back already
    try:
        fail_transaction(session, _rolled_back(session))
    except DBAPIError:
        pass  # the rollback was refused too: `note_refusal` marked the whole transaction, or the connection is gone


def _rolled_back(session: Session) -> TransactionRolledBack:
    error = TransactionRolledBack()
    error.database = session.info.get(_FIRST)
    return error


def _raise_rolled_back(session: Session) -> NoReturn:
    error = _rolled_back(session)
    try:
        raise error
    finally:
        error.__context__ = None  # an error being handled holds the row's values
