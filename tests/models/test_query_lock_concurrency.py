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


KEY_SHARE_LETS_OTHERS_ADD_CHILDREN = {"postgresql": True, "mssql": True, "mysql": False, "mariadb": False, "sqlite": False}
"""Whether another transaction's insert of a row that references a `key_share`-locked row goes ahead while the
lock is held (PostgreSQL's `FOR NO KEY UPDATE`; SQL Server's foreign-key check is not blocked by `UPDLOCK`), or
waits for it to end (InnoDB's foreign-key check waits for the row lock; SQLite's write lock)."""


async def test_key_share_lets_another_transaction_add_a_child_row_only_where_documented(database: Database) -> None:
    goes_ahead = KEY_SHARE_LETS_OTHERS_ADD_CHILDREN[database.engine.dialect.name]
    org = await make_org("one")
    customer_id = await make_customer(org)
    locked = asyncio.Event()
    order: list[str] = []

    async def first() -> None:
        async with context(actor=SYSTEM, org=org):
            await Customer.where(id=customer_id).for_update(key_share=True).first_or_fail()
            locked.set()
            await asyncio.sleep(HOLD * 3)  # the other transaction's insert is sent meanwhile
            order.append("released")

    async def second() -> None:
        await locked.wait()
        async with context(actor=SYSTEM, org=org):
            await Order(customer_id=customer_id, total=Decimal("5")).save()
        order.append("inserted")

    await asyncio.wait_for(asyncio.gather(first(), second()), timeout=30)
    assert order == (["inserted", "released"] if goes_ahead else ["released", "inserted"])


@pytest.mark.parametrize("read_first", [False, True], ids=["lock-first", "read-before-the-lock"])
async def test_locking_the_organization_then_its_rows_serialises_a_limit_check(
    database: Database, read_first: bool
) -> None:
    """The documented pattern: lock the organization row, then check and add its tenant rows. Two concurrent
    "add an order unless there is one" actions add exactly one, also when the action read something before the
    lock (a REST request's caller lookup does): on MySQL and MariaDB that read fixes the transaction's snapshot."""
    org = await make_org("one")
    customer_id = await make_customer(org)
    both_started = asyncio.Barrier(2)

    async def add_unless_one() -> bool:
        async with context(actor=SYSTEM, org=org) as ctx:
            if read_first:
                await Customer.find_or_fail(customer_id)
            await both_started.wait()
            await Organization.where(id=ctx.organization_id).for_update(key_share=True).first_or_fail()
            if await Order.query().order_by("id").limit(1).for_update().get():  # a locked read: always current
                return False
            await asyncio.sleep(0.1)  # widen the window an unlocked check would lose
            await Order(customer_id=customer_id, total=Decimal("5")).save()
            return True

    added = await asyncio.wait_for(asyncio.gather(add_unless_one(), add_unless_one()), timeout=30)
    assert sorted(added) == [False, True]
    async with context(actor=SYSTEM, org=org):
        assert await Order.query().count() == 1
