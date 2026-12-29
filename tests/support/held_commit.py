"""A commit under a test's control, on any database: held open, refused or never answered (17tnw2bwgrd).

`commit_gate` stands where SQLAlchemy hands the COMMIT to the driver (`Dialect.do_commit`), so what the test sees is a
commit that has started. Nothing is timed: the gate cancels, ends a time limit (`time_limits`), or waits to see a cancel
arrive, before it lets go.
"""

import asyncio
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from typing import Any

from sqlalchemy.util import await_only

from bast.database import Database


@contextmanager
def commit_gate(database: Database, at_commit: Callable[[Callable[[], None]], Awaitable[None]]) -> Generator[None]:
    """While open, the next commit runs `at_commit(commit)` in place of the driver's: call `commit()` to send it."""
    dialect: Any = database.engine.sync_engine.dialect
    real = dialect.do_commit
    waiting = [True]

    def do_commit(connection: Any) -> None:
        if not waiting:
            real(connection)
            return
        waiting.clear()

        sent: list[bool] = []
        await_only(at_commit(lambda: sent.append(True)))
        if sent:
            real(connection)

    dialect.do_commit = do_commit
    try:
        yield
    finally:
        del dialect.do_commit


async def seen_by(task: "asyncio.Task[Any]", cancels: int = 1) -> None:
    """Return once `task` has been asked to cancel `cancels` times and has had a turn to act on it."""
    while task.cancelling() < cancels:
        await asyncio.sleep(0)
    for _ in range(5):
        await asyncio.sleep(0)


@contextmanager
def time_limits() -> Generator[Callable[["asyncio.Task[Any]"], None]]:
    """While open, `end(task)` makes the innermost time limit (`asyncio.timeout`) `task` is in run out now, however long
    it was: the tests give long ones, so that a slow machine never ends one early."""
    entered: list[tuple[asyncio.Task[Any] | None, asyncio.Timeout]] = []
    enter, leave = asyncio.Timeout.__aenter__, asyncio.Timeout.__aexit__

    async def recorded(self: asyncio.Timeout) -> asyncio.Timeout:
        entered.append((asyncio.current_task(), self))
        return await enter(self)

    async def forgotten(self: asyncio.Timeout, *error: Any) -> bool | None:
        entered[:] = [pair for pair in entered if pair[1] is not self]
        return await leave(self, *error)

    def end(task: "asyncio.Task[Any]") -> None:
        limit = [limit for owner, limit in entered if owner is task and limit.when() is not None][-1]
        limit.reschedule(asyncio.get_running_loop().time())

    timeout: Any = asyncio.Timeout
    timeout.__aenter__, timeout.__aexit__ = recorded, forgotten
    try:
        yield end
    finally:
        timeout.__aenter__, timeout.__aexit__ = enter, leave
