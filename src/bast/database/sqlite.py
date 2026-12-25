"""The driver connection of Bast's SQLite engines: closing it always ends its transaction (17tnw2btraz).

A statement cancelled while it runs has its connection closed by SQLAlchemy, with no rollback first. SQLite keeps a
closed connection, its transaction and its locks for as long as a cursor of it still has rows to give
(`INSERT ... RETURNING`, a SELECT read halfway), which is until Python frees that cursor: every other write fails with
"database is locked" meanwhile. A rollback alone is not enough: outside WAL mode the open cursor goes on as a reader,
and another connection can then write but not commit. So `CleanClose` closes the connection's open cursors and rolls
back before it closes, whichever way the close comes (a cancel, the pool, `dispose()`, garbage collection).

A second cancel during that close makes SQLAlchemy stop the connection's thread. aiosqlite's `close()` then waits for a
stop of its own, which a thread already stopped never answers: the task never ends, and an event loop closing
meanwhile never returns. `SQLiteConnection` stops once.

One case is left to garbage collection: when the event loop itself closes while a cancelled statement still runs,
aiosqlite's thread ends with that statement, before the close it was asked for.

Imports aiosqlite: imported only for a SQLite engine (`create_engine`).
"""

import asyncio
import sqlite3
import weakref
from collections.abc import Callable
from contextlib import suppress
from typing import Any

import aiosqlite


class CleanClose(sqlite3.Connection):
    """A sqlite3 connection that ends its open cursors and its transaction before it closes. All of it runs on the
    connection's own thread, after any statement still running there. Neither step takes a lock, so none waits for
    another connection."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._cursors: weakref.WeakSet[sqlite3.Cursor] = weakref.WeakSet()
        super().__init__(*args, **kwargs)

    def cursor(self, *args: Any, **kwargs: Any) -> Any:
        cursor = super().cursor(*args, **kwargs)
        self._cursors.add(cursor)
        return cursor

    # sqlite3's own make their cursor without calling `cursor()`. These are what its documentation says they do.
    def execute(self, *args: Any) -> Any:
        return self.cursor().execute(*args)

    def executemany(self, *args: Any) -> Any:
        return self.cursor().executemany(*args)

    def executescript(self, *args: Any) -> Any:
        return self.cursor().executescript(*args)

    def close(self) -> None:
        try:
            for cursor in list(self._cursors):
                with suppress(sqlite3.Error):
                    cursor.close()
            with suppress(sqlite3.Error):  # closed already, or a rollback SQLite could not do
                self.rollback()
        finally:
            super().close()


class SQLiteConnection(aiosqlite.Connection):
    """An aiosqlite connection whose thread is stopped once, however many times it is asked to."""

    def __init__(self, connector: Callable[[], sqlite3.Connection], iter_chunk_size: int) -> None:
        super().__init__(connector, iter_chunk_size)
        self._stopping = False
        # A connection never closed must not keep the process alive. SQLAlchemy sets this on the connections it
        # makes itself, through the same private name: the only use of it in Bast (tests/database/test_sqlite_cancel.py
        # fails if aiosqlite renames it).
        self._thread.daemon = True

    def stop(self) -> "asyncio.Future[Any] | None":
        if self._stopping:
            return None  # nothing to wait for: the first stop closes the connection and ends the thread
        self._stopping = True
        return super().stop()  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]  # a bare Future

    async def close(self) -> None:
        if not self._stopping:
            await super().close()


def connect_sqlite(database: str, *, iter_chunk_size: int = 64, **kwargs: Any) -> SQLiteConnection:
    """`aiosqlite.connect(database, ...)`, as a `SQLiteConnection` (SQLAlchemy's `async_creator_fn`). `kwargs` are
    `sqlite3.connect`'s; a `factory` of the caller's own is kept, and then closes as sqlite3 does."""
    kwargs.setdefault("factory", CleanClose)
    return SQLiteConnection(lambda: sqlite3.connect(database, **kwargs), iter_chunk_size)
