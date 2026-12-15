"""A write that is never cancelled inside the database driver (17tnw2btr75, for the AI usage store's writes).

Cancelling a coroutine while its driver call runs tears the connection down instead of rolling it back.
SQLAlchemy invalidates the connection on the cancel and closes it, but aiosqlite's thread is still running the
statement (in SQLite's busy wait, say): when that statement then gets the file's write lock, nothing ever ends
its transaction, and the lock stays held by a connection nobody can reach. Every later write gets "database is
locked".

`cancel_safely(work)` runs `work` in a task of its own and keeps the caller's cancel out of it. Cancelled, it
waits while a statement, a commit or a rollback runs, then cuts `work` off: by cancelling its task, where it
awaits anything else (the pool, a fetch of rows a statement already returned), or, should `work` reach its
next statement or commit first, by `WriteAbandoned` raised there. Either way SQLAlchemy invalidates the
connection (closed, so never reused: the database rolls its transaction back as it closes, with no statement
left running to take a lock afterwards) and the context's own error path rolls the session back. Only then
does the caller's cancel go on. A statement is bounded by the database's own timeouts (SQLite's busy
timeout, the lock wait timeout), so the cleanup is too.

Narrow on purpose: only the usage store's writes go through it. The audit of every other place a database call
can be cancelled is ticket 17tnw2btraz.
"""

import asyncio
import contextvars
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session


class WriteAbandoned(Exception):
    """The write was cancelled: it stopped at a safe point, its connection invalidated."""


@dataclass
class _Write:
    abandoned: bool = False
    in_driver: int = 0
    """Driver calls in progress (a statement, a commit or a rollback)."""
    watchers: list[asyncio.Future[None]] = field(default_factory=list[asyncio.Future[None]])

    def moved(self) -> None:
        watchers, self.watchers = self.watchers, []
        for watcher in watchers:
            if not watcher.done():
                watcher.set_result(None)


_write: contextvars.ContextVar[_Write | None] = contextvars.ContextVar("bast_cancel_safe_write", default=None)


async def cancel_safely[T](work: Callable[[], Awaitable[T]]) -> T:
    """`work()`'s result; cancelled, `work` stops at its next safe point (see the module), and then the cancel
    is raised."""
    state = _Write()
    context = contextvars.copy_context()
    context.run(_write.set, state)

    async def run() -> T:
        return await work()

    task = asyncio.get_running_loop().create_task(run(), context=context)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.done():
            cleanup = asyncio.ensure_future(_abandon(task, state))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                pass  # cancelled again: the cleanup still runs to its end
        raise


async def _abandon(task: "asyncio.Task[Any]", state: _Write) -> None:
    state.abandoned = True
    while not task.done():
        if not state.in_driver:
            task.cancel()  # in Python (a pool's queue, the app's code): nothing of the driver's to cut off
            break
        moved = asyncio.get_running_loop().create_future()
        state.watchers.append(moved)
        await asyncio.wait({task, moved}, return_when=asyncio.FIRST_COMPLETED)
    await asyncio.wait({task})
    if not task.cancelled():
        task.exception()  # retrieved: the caller is told of the cancel, not of this


def _state() -> _Write | None:
    return _write.get()


def _entering(conn: Connection) -> None:
    state = _state()
    if state is None:
        return
    if state.abandoned:
        conn.invalidate()  # closed now, between driver calls: its transaction ends with it
        raise WriteAbandoned("the usage write was cancelled")
    state.in_driver += 1


def _left() -> None:
    state = _state()
    if state is None or not state.in_driver:
        return
    state.in_driver -= 1
    state.moved()


def _before_cursor_execute(conn: Connection, *_: Any) -> None:
    _entering(conn)


def _after_cursor_execute(*_: Any) -> None:
    _left()


def _handle_error(_: Any) -> None:
    _left()


def _before_commit(session: Session) -> None:
    state = _state()
    if state is not None and state.abandoned:
        session.connection().invalidate()
        raise WriteAbandoned("the usage write was cancelled")


def _on_commit(_: Connection) -> None:  # the connection-level commit: the driver's call follows
    state = _state()
    if state is not None:
        state.in_driver += 1


def _after_end(_: Session, *__: Any) -> None:  # the driver's commit or rollback has returned
    _left()


def _on_rollback(_: Connection) -> None:
    state = _state()
    if state is not None:
        state.in_driver += 1


event.listen(Engine, "before_cursor_execute", _before_cursor_execute)
event.listen(Engine, "after_cursor_execute", _after_cursor_execute)
event.listen(Engine, "handle_error", _handle_error)
event.listen(Engine, "commit", _on_commit)
event.listen(Engine, "rollback", _on_rollback)
event.listen(Session, "before_commit", _before_commit)
event.listen(Session, "after_commit", _after_end)
event.listen(Session, "after_rollback", _after_end)
