"""`Query.for_update()` (17tnw2bu3a5): a row lock taken through the model Query, scoped as `get()` is.

The locked SELECT is the one `get()` runs (the organization filter first, the soft-delete filter, the actor's
scopes, the filters), with the lock each database has: `FOR UPDATE` (PostgreSQL `FOR NO KEY UPDATE` for
`key_share`), SQL Server's `WITH (UPDLOCK, ROWLOCK)` hint, and on SQLite, which has no row locks, the
database's write lock taken first. These tests read the statements sent; the concurrency tests are in
`test_query_lock_concurrency.py`.
"""

from collections.abc import AsyncGenerator, Generator, Iterator
from contextlib import asynccontextmanager, contextmanager
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import event

from bast import Model, Q
from bast._context import Actor, context, open_context, system
from bast.database import Database
from bast.errors import ConfigurationError, NotFound
from bast.models import registry
from bast.models.aggregate import Count
from bast.models.query import Query
from bast.organizations import Organization
from bast.policies import scope
from tests.conftest import ALL_FEATURES
from tests.support.shop_models import Customer, Order

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

SYSTEM = system("test")
USER = Actor(type="user", id="5", roles=frozenset())

_LOCK: dict[str, dict[tuple[bool, bool, bool], str]] = {
    # (key_share, nowait, skip_locked) -> what the locking SELECT carries
    "postgresql": {
        (False, False, False): "FOR UPDATE",
        (True, False, False): "FOR NO KEY UPDATE",
        (False, True, False): "FOR UPDATE NOWAIT",
        (False, False, True): "FOR UPDATE SKIP LOCKED",
        (True, True, False): "FOR NO KEY UPDATE NOWAIT",
    },
    "mysql": {
        (False, False, False): "FOR UPDATE",
        (True, False, False): "FOR UPDATE",
        (False, True, False): "FOR UPDATE NOWAIT",
        (False, False, True): "FOR UPDATE SKIP LOCKED",
        (True, True, False): "FOR UPDATE NOWAIT",
    },
    "mssql": {
        (False, False, False): "WITH (UPDLOCK, ROWLOCK)",
        (True, False, False): "WITH (UPDLOCK, ROWLOCK)",
        (False, True, False): "WITH (UPDLOCK, ROWLOCK, NOWAIT)",
        (False, False, True): "WITH (UPDLOCK, ROWLOCK, READPAST)",
        (True, True, False): "WITH (UPDLOCK, ROWLOCK, NOWAIT)",
    },
}
_LOCK["mariadb"] = _LOCK["mysql"]


async def make_org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=slug.title(), slug=slug)
        await org.save()
        return org.id


async def make_customer(org_id: int, name: str = "Ada") -> int:
    async with context(actor=SYSTEM, org=org_id):
        customer = Customer(name=name, email=f"{name.lower()}@example.com")
        await customer.save()
        return customer.id


@contextmanager
def sent(database: Database) -> Generator[list[str]]:
    """Every statement sent while inside, whitespace collapsed."""
    seen: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        seen.append(" ".join(statement.split()))

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


def selects_of(statements: list[str], table: str) -> list[str]:
    return [s for s in statements if s.startswith("SELECT") and f"FROM {table}" in s]


def dialect(database: Database) -> str:
    return database.engine.dialect.name


# --- the lock each database has ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "options",
    [(False, False, False), (True, False, False), (False, True, False), (False, False, True), (True, True, False)],
    ids=["plain", "key_share", "nowait", "skip_locked", "key_share_nowait"],
)
async def test_a_locked_read_carries_the_lock_of_its_database(
    database: Database, options: tuple[bool, bool, bool]
) -> None:
    org = await make_org("one")
    customer_id = await make_customer(org)
    key_share, nowait, skip_locked = options
    with sent(database) as statements:
        async with context(actor=SYSTEM, org=org):
            found = await Customer.where(id=customer_id).for_update(
                key_share=key_share, nowait=nowait, skip_locked=skip_locked
            ).first()
    assert found is not None and found.id == customer_id
    [read] = selects_of(statements, "customers")
    expected = _LOCK.get(dialect(database), {}).get(options)
    if expected is None:  # SQLite: no row locks; the database's write lock is taken first (below)
        assert "FOR UPDATE" not in read and "UPDLOCK" not in read
    else:
        assert expected in read, read
        if expected.startswith("FOR UPDATE") and not nowait and not skip_locked:
            assert f"{expected} " not in read  # nothing more after it


async def test_an_unlocked_read_carries_no_lock(database: Database) -> None:
    org = await make_org("one")
    customer_id = await make_customer(org)
    with sent(database) as statements:
        async with context(actor=SYSTEM, org=org):
            await Customer.where(id=customer_id).first()
    [read] = selects_of(statements, "customers")
    assert "FOR UPDATE" not in read and "UPDLOCK" not in read and "FOR NO KEY" not in read


@pytest.mark.parametrize("run", ["get", "first", "first_or_fail", "paginate"])
async def test_every_way_of_running_a_locked_query_locks(database: Database, run: str) -> None:
    org = await make_org("one")
    customer_id = await make_customer(org)
    query = Customer.where(id=customer_id).for_update()
    with sent(database) as statements:
        async with context(actor=SYSTEM, org=org):
            if run == "paginate":
                await query.paginate(first=5)
            else:
                await getattr(query, run)()
    [read] = selects_of(statements, "customers")
    expected = _LOCK.get(dialect(database), {}).get((False, False, False))
    if expected is not None:
        assert expected in read, read


def _step(name: str, query: Query[Customer]) -> Query[Customer]:
    if name == "where":
        return query.where(name="Ada")
    if name == "order_by":
        return query.order_by("-name")
    if name == "limit":
        return query.limit(3)
    if name == "offset":
        return query.offset(0)
    return query.alive()


@pytest.mark.parametrize("step", ["where", "order_by", "limit", "offset", "alive"])
async def test_the_lock_is_kept_by_every_later_builder_step(database: Database, step: str) -> None:
    org = await make_org("one")
    customer_id = await make_customer(org)
    with sent(database) as statements:
        async with context(actor=SYSTEM, org=org):
            await _step(step, Customer.where(id=customer_id).for_update(nowait=True)).get()
    [read] = selects_of(statements, "customers")
    expected = _LOCK.get(dialect(database), {}).get((False, True, False))
    if expected is not None:
        assert expected in read, read


async def test_a_second_for_update_replaces_the_first(database: Database) -> None:
    org = await make_org("one")
    customer_id = await make_customer(org)
    with sent(database) as statements:
        async with context(actor=SYSTEM, org=org):
            await Customer.where(id=customer_id).for_update(nowait=True).for_update(skip_locked=True).get()
    [read] = selects_of(statements, "customers")
    expected = _LOCK.get(dialect(database), {}).get((False, False, True))
    if expected is not None:
        assert expected in read and "NOWAIT" not in read, read


@pytest.mark.parametrize("order", ["offset_then_lock", "lock_then_offset"])
async def test_a_locked_read_with_an_offset_skips_rows_and_locks(database: Database, order: str) -> None:
    org = await make_org("one")
    await make_customer(org, "Ada")
    second = await make_customer(org, "Bea")
    base = Customer.query().order_by("id")
    query = base.offset(1).for_update() if order == "offset_then_lock" else base.for_update().offset(1)
    with sent(database) as statements:
        async with context(actor=SYSTEM, org=org):
            found = await query.get()
    assert [c.id for c in found] == [second]
    [read] = selects_of(statements, "customers")
    expected = _LOCK.get(dialect(database), {}).get((False, False, False))
    if expected is not None:
        assert expected in read, read


def test_for_update_returns_a_new_query_and_leaves_the_original_unlocked() -> None:
    base = Customer.where(name="Ada")
    locked = base.for_update()
    assert locked is not base
    assert isinstance(locked, Query)
    assert base._lock is None  # pyright: ignore[reportPrivateUsage]
    assert locked._lock is not None  # pyright: ignore[reportPrivateUsage]


# --- refusals ---------------------------------------------------------------------------------------------------


def test_nowait_with_skip_locked_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="nowait.*skip_locked"):
        Customer.query().for_update(nowait=True, skip_locked=True)


async def test_a_locked_count_is_refused(database: Database) -> None:
    org = await make_org("one")
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(ConfigurationError, match="for_update"):
            await Customer.query().for_update().count()


async def test_a_locked_numbered_page_is_refused_before_any_statement(database: Database) -> None:
    org = await make_org("one")
    await make_customer(org)
    with sent(database) as statements:
        async with context(actor=SYSTEM, org=org):
            with pytest.raises(ConfigurationError, match=r"page\(\) of a locked query"):
                await Customer.query().for_update().page(1, 10)
    assert selects_of(statements, "customers") == []


def test_a_locked_aggregate_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="for_update"):
        Order.query().for_update().aggregate(n=Count())


async def test_a_locked_update_is_refused(database: Database) -> None:
    org = await make_org("one")
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(ConfigurationError, match="for_update"):
            await Order.query().for_update().update(total=Decimal("1"))


@asynccontextmanager
async def read_only_context(org: int) -> AsyncGenerator[None]:
    async with open_context(
        actor=SYSTEM, org=org, via="internal", label="read-only", defer_events=False, read_only=True, audit_writes=False
    ):
        yield


@pytest.mark.parametrize("run", ["get", "first", "first_or_fail", "paginate"])
async def test_a_locked_query_in_a_read_only_context_is_refused_before_any_statement(
    database: Database, run: str
) -> None:
    org = await make_org("one")
    customer_id = await make_customer(org)
    query = Customer.where(id=customer_id).for_update()
    with sent(database) as statements:
        with pytest.raises(ConfigurationError, match="read-only"):
            async with read_only_context(org):
                await (query.paginate(first=5) if run == "paginate" else getattr(query, run)())
    assert selects_of(statements, "customers") == []


# --- the lock never reaches past the scope -----------------------------------------------------------------------


async def test_a_locked_read_of_another_organizations_row_finds_nothing(database: Database) -> None:
    mine, theirs = await make_org("one"), await make_org("two")
    their_customer = await make_customer(theirs, "Grace")
    async with context(actor=SYSTEM, org=mine):
        assert await Customer.where(id=their_customer).for_update().first() is None
        assert await Customer.where(id=their_customer).for_update().get() == []
        with pytest.raises(NotFound):
            await Customer.where(id=their_customer).for_update().first_or_fail()
    async with context(actor=SYSTEM, org=theirs):  # and it is there, for its own organization
        assert await Customer.where(id=their_customer).for_update().first() is not None


async def test_a_locked_read_with_no_organization_finds_no_tenant_row(database: Database) -> None:
    org = await make_org("one")
    customer_id = await make_customer(org)
    async with context(actor=SYSTEM, org=None):
        assert await Customer.where(id=customer_id).for_update().first() is None


async def test_a_locked_read_keeps_the_actors_policy_scope(database: Database, policy_registry: None) -> None:
    org = await make_org("one")
    ada, grace = await make_customer(org, "Ada"), await make_customer(org, "Grace")

    @scope(Customer)
    def only_ada(actor: Actor, query: Query[Customer]) -> Query[Customer]:
        return query.where(name="Ada")

    async with context(actor=USER, org=org):
        assert await Customer.where(id=grace).for_update().first() is None
        found = await Customer.where(id=ada).for_update().first()
        assert found is not None and found.id == ada


async def test_a_locked_read_refreshes_a_record_the_context_already_holds(database: Database) -> None:
    org = await make_org("one")
    customer_id = await make_customer(org, "Ada")
    async with context(actor=SYSTEM, org=org):
        held = await Customer.find_or_fail(customer_id)
        assert held.name == "Ada"
        async with context(actor=SYSTEM, org=org):  # another transaction renames it and commits
            other = await Customer.find_or_fail(customer_id)
            other.name = "Ada Lovelace"
            await other.save()
        locked = await Customer.where(id=customer_id).for_update().first_or_fail()
        assert locked is held
        assert held.name == "Ada Lovelace"


# --- a global model whose rows belong to an organization: the lock must name it -----------------------------------


@pytest.fixture
def seat() -> Iterator[type[Model]]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class LockSeat(Model):  # a global model whose rows belong to an organization, as Membership's do
            organization: Organization
            role: str = "member"

            class Meta:
                global_model = True

        registry.configure(features=frozenset(ALL_FEATURES))
        yield LockSeat


async def seats(model: type[Model], *orgs: int) -> list[int]:
    async with context(actor=SYSTEM, org=None):
        made = [model(organization_id=org) for org in orgs]
        for record in made:
            await record.save()
        return [record.id for record in made]


@pytest.mark.parametrize("org_in_context", [True, False])
async def test_a_lock_of_an_organizations_rows_must_filter_its_organization(
    seat: type[Model], database: Database, org_in_context: bool
) -> None:
    one, two = await make_org("one"), await make_org("two")
    await seats(seat, one, two)
    async with context(actor=SYSTEM, org=one if org_in_context else None):
        with pytest.raises(
            ConfigurationError,
            match=r"LockSeat rows belong to an organization through organization_id, and a global model gets no "
            r"organization filter: for_update\(\) needs the query to filter organization_id",
        ):
            await seat.query().for_update().first()
        with pytest.raises(ConfigurationError, match="organization_id"):
            await seat.where(Q(organization_id=one) | Q(id=1)).for_update().get()  # an OR does not hold it to one
        assert len(await seat.query().get()) == 2  # reads are unchanged


@pytest.mark.parametrize("filters", ["equals", "in"])
async def test_a_lock_filtered_to_one_organization_runs_and_locks_only_its_rows(
    seat: type[Model], database: Database, filters: str
) -> None:
    one, two = await make_org("one"), await make_org("two")
    mine, _theirs = await seats(seat, one, two)
    query = seat.where(organization_id=one) if filters == "equals" else seat.where(organization_id__in=[one])
    async with context(actor=SYSTEM, org=one):
        assert [s.id for s in await query.for_update().get()] == [mine]
