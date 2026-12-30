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

`refuse_failed` stops what goes past `guarded`: a statement on the session's connection, and a commit through the
transaction itself. `BastTransaction` does the same for the transactions the session hands out (`begin_nested()`).

A savepoint therefore undoes only itself (`session.begin_nested()`), and the work around it goes on; one that a caught
refusal finished raises as its block ends, since its work is gone. What was added, changed or deleted in the session
between the refusal and the end of the block goes too (`_discard_pending`), and so it does after a savepoint ended by
hand inside its block, once a call in the block was refused for that. When the server refuses the rollback to a
savepoint, it has already dropped the whole transaction, so all of it is marked. A savepoint opened on the connection
rather than the session belongs to the code that opened it, which rolls back to it itself: SQLAlchemy's own is
recognised, and one made by hand is announced with `OWN_SAVEPOINT_KEY` in `session.info`, which holds the task that
made it."""

import asyncio

from collections.abc import Callable
from functools import wraps
from typing import Any, Final, NoReturn, cast, override

from sqlalchemy.engine import Connection, ExceptionContext, RootTransaction, Transaction
from sqlalchemy.exc import DBAPIError, InvalidRequestError, PendingRollbackError, StatementError
from sqlalchemy.orm import Session, SessionTransaction
from sqlalchemy.orm.session import SessionTransactionState
from sqlalchemy.sql.elements import RollbackToSavepointClause

from bast._context import OWN_SAVEPOINT_KEY
from bast.database.refusal import refusal_of
from bast.errors import TransactionRolledBack

_MARKED: Final = "bast_refused_transaction"
"""In `session.info`: the transaction (`SessionTransaction`) a refused statement ran in, until it is rolled back."""

_FIRST: Final = "bast_first_refusal"
"""In `session.info`: the `DatabaseRefusal` that finished the transaction, named on every `TransactionRolledBack`."""


_ACTIVE: Final = SessionTransactionState.ACTIVE

GIVEN_UP: Final = "bast_given_up"
"""In `session.info`: the database did not answer the session's COMMIT in time, and nobody waits for it any more
(`bast.database.session`). Nothing else may use the session: it would begin a transaction that nobody ends."""


def undisturbed(session: Session) -> bool:
    """Whether nothing is wrong with `session`: no refusal noted, not given up, and in no transaction or an active one.
    None of the checks in this module does anything then, so each is skipped: they surround every statement of every
    context. Anything else, also a state SQLAlchemy passes through, gets them all. Reads `Session._transaction` and
    `SessionTransaction._state`: the public ways to ask cost several calls each (17tnw2bx7vp), and `Session.is_active` does
    not say whether the session was given up. tests/database/test_undisturbed_session.py pins what they mean."""
    info = session.info
    if _MARKED in info or GIVEN_UP in info:
        return False
    transaction = session._transaction  # pyright: ignore[reportPrivateUsage]
    return transaction is None or transaction._state is _ACTIVE  # pyright: ignore[reportPrivateUsage]


def refuse_given_up(session: Session) -> None:
    if GIVEN_UP in session.info:
        raise TransactionRolledBack(
            "The database did not say whether the commit of this context was saved, so the context is finished. "
            "Let the cancellation leave it, or open a new one"
        )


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
    if OWN_SAVEPOINT_KEY in session.info and session.info[OWN_SAVEPOINT_KEY] is asyncio.current_task():
        return
    holder, held = _holder(session, root, connection)
    innermost = connection.get_nested_transaction()
    if innermost is not None and innermost is not held:
        return  # opened on the connection (`connection.begin_nested()`)
    session.info.setdefault(_FIRST, refusal_of(error))
    session.info.setdefault(_MARKED, holder)  # in a flush too: code in one of its events may swallow the error


def _holder(
    session: Session, root: SessionTransaction, connection: Connection
) -> tuple[SessionTransaction, Transaction | None]:
    """The innermost transaction or savepoint of `session` that covers `connection`, and its transaction there. Reads
    `Session._transaction` and `SessionTransaction._connections`: SQLAlchemy has no public way to ask which savepoint a
    session transaction holds."""
    transaction: Any = cast(Any, session)._transaction
    while transaction is not None:
        if connection in transaction._connections:
            return transaction, transaction._connections[connection][1]
        transaction = transaction.parent
    return root, None


def forget_ended(session: Session, transaction: SessionTransaction) -> None:
    """`after_transaction_end`: what was noted of a transaction or savepoint ends with it."""
    if not transaction.nested and transaction.parent is not None:
        return  # a flush's own bracket, not a transaction
    if _MARKED not in session.info and _FIRST not in session.info:
        return
    if session.info.get(_MARKED) is transaction:
        del session.info[_MARKED]
    if _MARKED not in session.info:
        session.info.pop(_FIRST, None)


def _has_failed(session: Session) -> bool:
    """Whether the innermost transaction of `session` was rolled back and waits for its owner to end it.
    `Session.is_active` cannot tell: it is False too while a connection is being set up."""
    transaction: Any = cast(Any, session)._transaction
    return transaction is not None and transaction._state is SessionTransactionState.DEACTIVE


def root_has_failed(session: Session) -> bool:
    """Whether all of the session's transaction was rolled back, so that not even a savepoint is left to end."""
    root: Any = session.get_transaction()
    return root is not None and root._state is SessionTransactionState.DEACTIVE


def refuse_failed(session: Session, connection: Connection | None = None) -> None:
    """Raise when a refused statement finished the session's transaction, rolled back already or not: a statement sent
    on the session's `connection`, and a commit through the transaction itself, reach the database past `guarded`."""
    if undisturbed(session):
        return
    failed = _has_failed(session)
    if not failed and _MARKED not in session.info:
        return
    if failed and connection is not None:
        _end_stray_transaction(session, connection)
    _raise_rolled_back(session)


def _end_stray_transaction(session: Session, connection: Connection) -> None:
    """End the transaction that `connection`, used after the session's one was rolled back, has just begun for itself:
    nothing else would, and a request's next session on that connection would join it."""
    held = cast(Any, session.get_transaction())._connections.get(connection)
    current = connection.get_transaction()
    if held is not None and isinstance(held[1], RootTransaction) and current is not None and current is not held[1]:
        current.rollback()


def fail_transaction(session: Session, error: BaseException) -> None:
    """Roll the session's transaction (its innermost savepoint) back and leave it failed by `error`, as SQLAlchemy does
    when a flush fails: every later use of it, its commit included, raises `TransactionRolledBack` until it is rolled
    back. Uses `Session._autobegin_t`, `SessionTransaction._begin` and `rollback(_capture_exception=True)`,
    SQLAlchemy's own flush-failure path (private API, pinned by tests/test_builtin_soft_delete.py and
    tests/database/test_refused_statement.py)."""
    refusal = refusal_of(error) if isinstance(error, StatementError) else getattr(error, "database", None)
    if refusal is not None:
        session.info.setdefault(_FIRST, refusal)
    if _has_failed(session):
        return  # the refusal of a statement the session sent has done it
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
        if not undisturbed(self):
            refuse_given_up(self)
            _roll_back_marked(self)
            if self.get_transaction() is not None and not self.is_active:
                _raise_rolled_back(self)
        try:
            result = method(self, *args, **kwargs)
        except PendingRollbackError:  # a lost connection, or a transaction that failed inside `method`
            pass
        except InvalidRequestError:
            _note_use_after_end(self)
            raise
        except DBAPIError:
            _roll_back_marked(self)
            raise
        else:
            if undisturbed(self):
                return result
            _roll_back_marked(self)  # a refusal swallowed in an event of the flush that `method` ran
            if not _has_failed(self):
                return result
        _raise_rolled_back(self)

    return cast(F, run)


def _note_use_after_end(session: Session) -> None:
    """Note on the transaction whose `async with` block the session is in that a call was refused because it has ended:
    SQLAlchemy refuses every use of the session then, until the block ends. Reads `Session._trans_context_manager`, as
    its check does (private API, pinned by tests/database/test_save_after_refusal_in_savepoint.py)."""
    block: Any = cast(Any, session)._trans_context_manager
    if block is not None and block._state is SessionTransactionState.CLOSED:
        block.used_after_end = True


class BastTransaction(SessionTransaction):
    """A transaction or savepoint of a `BastSession`. Ending it normally once a refusal has rolled it back raises
    `TransactionRolledBack`: SQLAlchemy closes it without a word, or names the driver's error, which can hold values.
    However its block ends then, the changes still pending are discarded, as its `rollback()` does (17tnw2bx91h)."""

    used_after_end: bool = False
    """The transaction was ended by hand inside its block, and a later call in the block was refused for that
    (`_note_use_after_end`): what is pending as the block ends is discarded. While nothing was refused it stays, since
    nothing told the app that its changes would go."""

    @override
    def commit(self, _to_root: bool = False) -> None:
        session = self.session
        if not undisturbed(session):
            _roll_back_marked(session)
            if _has_failed(session):
                _raise_rolled_back(session)
        try:
            super().commit(_to_root=_to_root)
            return
        except PendingRollbackError:
            pass
        _raise_rolled_back(session)

    @override
    def __exit__(self, type_: Any, value: Any, traceback: Any) -> None:
        session = self.session
        if self.used_after_end:
            _discard_pending(session)
        if type_ is not None:
            if self._state is SessionTransactionState.DEACTIVE:
                _discard_pending(session)
            super().__exit__(type_, value, traceback)
            return
        if _MARKED in session.info:
            _roll_back_marked(session)
        failed = _rolled_back(session) if self._state is SessionTransactionState.DEACTIVE else None
        if failed is not None:
            _discard_pending(session)
        super().__exit__(None, None, None)
        if failed is not None:
            _raise(failed)


def _discard_pending(session: Session) -> None:
    """Discard what is pending in `session` as a block ends whose transaction ended before it: a `save()` that raised,
    say. SQLAlchemy only closes such a transaction, so the one around it would write those changes. Nothing pending is
    older than that end: opening a savepoint, committing it and rolling it back each leave nothing pending."""
    for obj in session.deleted:
        session.expire(obj)  # forgets the records it holds, which `add` would bring into the session with it
        session.add(obj)  # no longer to be deleted
    for obj in session.new:
        if obj in session:  # an app's own relation can take a record along with the one that holds it
            session.expunge(obj)
    for obj in session.dirty:
        session.expire(obj)


def make_bast_transaction(session: Session, transaction: SessionTransaction) -> None:
    """`after_transaction_create`: SQLAlchemy has no setting for the class of a session's transactions."""
    if transaction.nested or transaction.parent is None:  # else a flush's own bracket
        transaction.__class__ = BastTransaction


def begin(self: Session, nested: bool = False) -> SessionTransaction:
    """`Session.begin`, with a savepoint sent at once on every connection the session already uses. SQLAlchemy sends it
    at the session's first statement inside, so statements on a connection held from before would run outside it."""
    outer: Any = cast(Any, self)._transaction
    transaction = Session.begin(self, nested=nested)
    if nested and outer is not None:
        try:
            for connection in {entry[0] for entry in outer._connections.values()}:
                cast(Any, transaction)._connection_for_bind(connection, None)
        except BaseException:
            transaction.close()
            raise
    return transaction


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
    _raise(_rolled_back(session))


def _raise(error: TransactionRolledBack) -> NoReturn:
    try:
        raise error
    finally:
        error.__context__ = None  # an error being handled holds the row's values
