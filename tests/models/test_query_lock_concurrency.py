"""`Query.for_update()` (17tnw2bu3a5) between two real transactions, on every database.

A second locker waits for the first to commit and then reads what it wrote. `nowait` answers `Busy` instead of
waiting; `skip_locked` leaves the locked row out. On SQLite, which has no row locks, the lock is the database's
write lock: the second locker waits for it just the same, and `skip_locked` reads every row once it has it.
"""

import asyncio
from decimal import Decimal

import pytest
from sqlalchemy.exc import DBAPIError

from bast._context import context, system
from bast.database import Database, DatabaseSessions
from bast.errors import Busy
from bast.organizations import Organization
from tests.models.test_query_lock import make_customer, make_org
from tests.support.shop_models import Customer, Order

SYSTEM = system("test")
HOLD = 0.3
"""How long the first locker holds its lock once the second has started waiting on it."""


def is_sqlite(database: Database) -> bool:
    return database.engine.dialect.name == "sqlite"


async def test_a_second_locker_waits_for_the_first_to_commit_and_reads_its_write(database: Database) -> None:
    org = await make_org("one")
    customer_id = await make_customer(org, "Ada")
    locked, waiting = asyncio.Event(), asyncio.Event()

    async def first() -> None:
        async with context(actor=SYSTEM, org=org):
            customer = await Customer.where(id=customer_id).for_update().first_or_fail()
            locked.set()
            await waiting.wait()
            await asyncio.sleep(HOLD)  # the second locker is queued on the lock meanwhile
            customer.name = "Ada Lovelace"
            await customer.save()

    async def second() -> str:
        await locked.wait()
        async with context(actor=SYSTEM, org=org):
            waiting.set()
            customer = await Customer.where(id=customer_id).for_update().first_or_fail()
            return customer.name

    _, name = await asyncio.wait_for(asyncio.gather(first(), second()), timeout=30)
    assert name == "Ada Lovelace"  # read after the first committed, not before


async def test_nowait_is_busy_while_another_transaction_holds_the_lock(database: Database) -> None:
    org = await make_org("one")
    customer_id = await make_customer(org)
    locked, tried = asyncio.Event(), asyncio.Event()

    async def first() -> None:
        async with context(actor=SYSTEM, org=org):
            await Customer.where(id=customer_id).for_update().first_or_fail()
            locked.set()
            await tried.wait()

    async def second() -> tuple[BaseException | None, float]:
        await locked.wait()
        error: BaseException | None = None
        waited = 0.0
        try:
            async with context(actor=SYSTEM, org=org):
                started = asyncio.get_running_loop().time()
                try:
                    await Customer.where(id=customer_id).for_update(nowait=True).first()
                except DBAPIError as exc:
                    error = exc
                    raise
                finally:
                    # Now, not once the context has ended: its failure's audit entry is a write, which waits
                    # on SQLite for the first transaction's write lock.
                    waited = asyncio.get_running_loop().time() - started
                    tried.set()
        except DBAPIError:
            pass
        return error, waited

    _, (error, waited) = await asyncio.wait_for(asyncio.gather(first(), second()), timeout=30)
    assert error is not None, "nowait waited for the lock and read the row"
    assert isinstance(DatabaseSessions().translate_error(error), Busy)
    assert waited < 5  # at once, not after a lock wait timeout


async def test_nowait_takes_a_free_lock(database: Database) -> None:
    org = await make_org("one")
    customer_id = await make_customer(org)
    async with context(actor=SYSTEM, org=org):
        assert await Customer.where(id=customer_id).for_update(nowait=True).first() is not None


async def test_skip_locked_leaves_out_the_row_another_transaction_holds(database: Database) -> None:
    org = await make_org("one")
    ada, grace = await make_customer(org, "Ada"), await make_customer(org, "Grace")
    locked, read = asyncio.Event(), asyncio.Event()

    async def first() -> None:
        async with context(actor=SYSTEM, org=org):
            await Customer.where(id=ada).for_update().first_or_fail()
            locked.set()
            if is_sqlite(database):  # the second waits for the write lock: let it go once it has started
                await asyncio.sleep(HOLD)
            else:
                await read.wait()

    async def second() -> list[int]:
        await locked.wait()
        try:
            async with context(actor=SYSTEM, org=org):
                return [c.id for c in await Customer.query().order_by("id").for_update(skip_locked=True).get()]
        finally:
            read.set()

    _, ids = await asyncio.wait_for(asyncio.gather(first(), second()), timeout=30)
    assert ids == ([ada, grace] if is_sqlite(database) else [grace])


async def test_key_share_does_not_block_a_row_that_references_the_locked_one(database: Database) -> None:
    if database.engine.dialect.name != "postgresql":
        pytest.skip("FOR NO KEY UPDATE is PostgreSQL's; elsewhere key_share is the same lock as FOR UPDATE")
    org = await make_org("one")
    customer_id = await make_customer(org)
    locked, inserted = asyncio.Event(), asyncio.Event()

    async def first() -> None:
        async with context(actor=SYSTEM, org=org):
            await Customer.where(id=customer_id).for_update(key_share=True).first_or_fail()
            locked.set()
            await asyncio.wait_for(inserted.wait(), timeout=10)  # the insert finishes while the lock is held

    async def second() -> None:
        await locked.wait()
        async with context(actor=SYSTEM, org=org):
            await Order(customer_id=customer_id, total=Decimal("5")).save()
        inserted.set()

    await asyncio.wait_for(asyncio.gather(first(), second()), timeout=30)


async def test_locking_the_organization_then_its_rows_serialises_a_limit_check(database: Database) -> None:
    """The documented pattern: lock the organization row, then check and add its tenant rows. Two concurrent
    "add an order unless there is one" actions add exactly one."""
    org = await make_org("one")
    customer_id = await make_customer(org)
    both_started = asyncio.Barrier(2)

    async def add_unless_one() -> bool:
        await both_started.wait()
        async with context(actor=SYSTEM, org=org) as ctx:
            await Organization.where(id=ctx.organization_id).for_update(key_share=True).first_or_fail()
            if await Order.query().count():
                return False
            await asyncio.sleep(0.1)  # widen the window an unlocked check would lose
            await Order(customer_id=customer_id, total=Decimal("5")).save()
            return True

    added = await asyncio.wait_for(asyncio.gather(add_unless_one(), add_unless_one()), timeout=30)
    assert sorted(added) == [False, True]
    async with context(actor=SYSTEM, org=org):
        assert await Order.query().count() == 1
