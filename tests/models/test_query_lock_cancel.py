"""A cancelled `for_update()` never leaves SQLite's write lock held (17tnw2bu3a5; 17tnw2btraz is the wider audit).

On SQLite the lock is the database's write lock, taken by a statement that may wait in SQLite's busy wait. A
task cancelled while it holds the lock, or while that statement waits for it, must leave the database writable
once the other transaction ends: a later write succeeds at once, not "database is locked".
"""

import asyncio
from typing import Any

import pytest
from sqlalchemy import event

from bast._context import context, system
from bast.database import Database
from tests.models.test_query_lock import make_customer, make_org
from tests.support.shop_models import Customer

SYSTEM = system("test")


@pytest.fixture(autouse=True)
def _sqlite_only(database: Database) -> None:
    if database.engine.dialect.name != "sqlite":
        pytest.skip("SQLite's database write lock; the other databases' row locks end with their transaction")


async def rename(org: int, customer_id: int, name: str) -> None:
    async with context(actor=SYSTEM, org=org):
        customer = await Customer.find_or_fail(customer_id)
        customer.name = name
        await customer.save()


async def name_of(org: int, customer_id: int) -> str:
    async with context(actor=SYSTEM, org=org):
        return (await Customer.find_or_fail(customer_id)).name


async def test_a_task_cancelled_while_it_holds_the_lock_releases_it(database: Database) -> None:
    org = await make_org("one")
    customer_id = await make_customer(org, "Ada")
    locked = asyncio.Event()

    async def holder() -> None:
        async with context(actor=SYSTEM, org=org):
            await Customer.where(id=customer_id).for_update().first_or_fail()
            locked.set()
            await asyncio.Event().wait()  # until cancelled

    task = asyncio.ensure_future(holder())
    await asyncio.wait_for(locked.wait(), timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(rename(org, customer_id, "Ada Lovelace"), timeout=10)
    assert await name_of(org, customer_id) == "Ada Lovelace"


@pytest.mark.parametrize("release_after", [0.0, 1.0], ids=["released-at-once", "released-later"])
async def test_a_task_cancelled_while_it_waits_for_the_lock_does_not_take_it_later(
    database: Database, release_after: float
) -> None:
    org = await make_org("one")
    customer_id = await make_customer(org, "Ada")
    locked, release = asyncio.Event(), asyncio.Event()
    waiting: list[str] = []
    waiter_sent = asyncio.Event()

    def note(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        task = asyncio.current_task()
        if task is not None and task.get_name() == "waiter" and statement.startswith("UPDATE customers"):
            waiting.append(statement)
            waiter_sent.set()

    async def holder() -> None:
        async with context(actor=SYSTEM, org=org):
            await Customer.where(id=customer_id).for_update().first_or_fail()
            locked.set()
            await release.wait()

    async def waiter() -> None:
        await locked.wait()
        async with context(actor=SYSTEM, org=org):
            await Customer.where(id=customer_id).for_update().first_or_fail()
            await asyncio.Event().wait()  # never reached before the cancel, if the lock works

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", note)
    try:
        held = asyncio.ensure_future(holder())
        waits = asyncio.create_task(waiter(), name="waiter")
        await asyncio.wait_for(waiter_sent.wait(), timeout=10)
        await asyncio.sleep(0.2)  # in SQLite's busy wait now
        waits.cancel()
        await asyncio.sleep(release_after)
        release.set()  # the holder commits while the cancelled statement may still be waiting
        await asyncio.wait_for(held, timeout=10)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(waits, timeout=10)
    finally:
        event.remove(engine, "before_cursor_execute", note)
    assert waiting, "the waiter never reached the lock"
    await asyncio.sleep(0.5)  # time for a cancelled statement still running to take the lock, if it can
    await asyncio.wait_for(rename(org, customer_id, "Ada Lovelace"), timeout=10)
    assert await name_of(org, customer_id) == "Ada Lovelace"
