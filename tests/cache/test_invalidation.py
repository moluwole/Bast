"""Invalidation: what a context writes through the models invalidates the models' tags once it commits (a
tenant row in its organization, a global model and a bulk statement across organizations); an action's
`invalidates` after it commits; nothing for a rollback; and an unreachable store never fails the write."""

import logging
from decimal import Decimal

import pytest
from sqlalchemy import update

from bast import Bast
from bast._context import context
from bast.actions import registry
from bast.cache import cache
from bast.hooks import get_hooks
from bast.pipeline import run_action
from tests.cache.test_api import DownStore
from tests.support.cache_app import SYSTEM, app, make_org  # noqa: F401  # the fixture
from tests.support.shop_models import Country, Customer, Order

pytestmark = pytest.mark.usefixtures("app")


async def remember_in(org: int | None, key: str, tags: tuple[object, ...]) -> None:
    async with context(actor=SYSTEM, org=org):
        assert await cache.set(key, org or 0, ttl=60, tags=tags)


async def cached_in(org: int | None, key: str) -> object:
    async with context(actor=SYSTEM, org=org):
        return await cache.get(key)


async def test_saving_a_tenant_row_invalidates_its_model_in_its_organization_only():
    one, two = await make_org("one"), await make_org("two")
    for org in (one, two):
        await remember_in(org, "customers", (Customer,))
        await remember_in(org, "orders", (Order,))
    async with context(actor=SYSTEM, org=one):
        await Customer(name="Ada", email="ada@x.io").save()
    assert await cached_in(one, "customers") is None  # already, as the context exits: read-your-writes
    assert await cached_in(one, "orders") == one  # another model's tag
    assert await cached_in(two, "customers") == two  # another organization


async def test_updating_and_deleting_invalidate_too():
    one = await make_org("one")
    async with context(actor=SYSTEM, org=one):
        customer = Customer(name="Ada", email="ada@x.io")
        await customer.save()
    await remember_in(one, "k", (Customer,))
    async with context(actor=SYSTEM, org=one):
        found = await Customer.find_or_fail(customer.id)
        found.name = "Ada L."
        await found.save()
    assert await cached_in(one, "k") is None
    await remember_in(one, "k", (Customer,))
    async with context(actor=SYSTEM, org=one):
        await (await Customer.find_or_fail(customer.id)).delete()
    assert await cached_in(one, "k") is None


async def test_a_read_only_context_invalidates_nothing():
    one = await make_org("one")
    await remember_in(one, "k", (Customer,))
    async with context(actor=SYSTEM, org=one):
        await Customer.query().count()
    assert await cached_in(one, "k") == one


async def test_writing_a_global_model_invalidates_every_organization():
    one, two = await make_org("one"), await make_org("two")
    for org in (one, two, None):
        await remember_in(org, "countries", (Country,))
    async with context(actor=SYSTEM, org=one):
        await Country(name="Kenya", code="KE").save()
    for org in (one, two, None):
        assert await cached_in(org, "countries") is None


async def test_a_bulk_statement_invalidates_its_model_in_every_organization():
    one, two = await make_org("one"), await make_org("two")
    for org in (one, two):
        await remember_in(org, "customers", (Customer,))
    async with context(actor=SYSTEM, org=one) as ctx:
        await ctx.session.execute(update(Customer).where(Customer.id == -1).values(name="x"))  # pyright: ignore[reportArgumentType]
    assert await cached_in(one, "customers") is None
    assert await cached_in(two, "customers") is None


async def test_a_rolled_back_write_invalidates_nothing():
    one = await make_org("one")
    await remember_in(one, "k", (Customer,))
    with pytest.raises(RuntimeError):
        async with context(actor=SYSTEM, org=one):
            await Customer(name="Ada", email="ada@x.io").save()
            raise RuntimeError("roll it back")
    assert await cached_in(one, "k") == one


async def test_an_action_invalidates_what_it_declares_once_it_commits():
    one, two = await make_org("one"), await make_org("two")
    for org in (one, two):
        await remember_in(org, "report", ("reports",))
    actor = SYSTEM
    await run_action(registry["refresh_report"], {}, actor=actor, organization_id=one, via="internal")
    assert await cached_in(one, "report") is None
    assert await cached_in(two, "report") == two


async def test_a_failed_action_invalidates_nothing():
    one = await make_org("one")
    await remember_in(one, "report", ("reports",))
    await remember_in(one, "customers", (Customer,))
    with pytest.raises(RuntimeError):
        await run_action(registry["refresh_report"], {"fail": True}, actor=SYSTEM, organization_id=one, via="internal")
    with pytest.raises(RuntimeError):
        await run_action(registry["add_customer_then_fail"], {"name": "x"}, actor=SYSTEM, organization_id=one, via="internal")
    assert await cached_in(one, "report") == one
    assert await cached_in(one, "customers") == one


async def test_an_action_writing_a_model_invalidates_it():
    one = await make_org("one")
    await remember_in(one, "countries", (Country,))
    await run_action(
        registry["add_country"], {"name": "Ghana", "code": "GH"}, actor=SYSTEM, organization_id=one, via="internal"
    )
    assert await cached_in(one, "countries") is None


async def test_an_unreachable_store_never_fails_the_write(app: Bast, caplog: pytest.LogCaptureFixture):  # noqa: F811
    one = await make_org("one")
    runtime = get_hooks().cache
    assert runtime is not None
    runtime.stores = {"memory": DownStore()}  # pyright: ignore[reportAttributeAccessIssue]
    with caplog.at_level(logging.WARNING, logger="bast.cache"):
        async with context(actor=SYSTEM, org=one):
            customer = Customer(name="Ada", email="ada@x.io")
            await customer.save()
    async with context(actor=SYSTEM, org=one):
        assert await Customer.find(customer.id) is not None
    assert "did not take an invalidation" in caplog.text


async def test_decimal_is_fine_in_a_tagged_value():
    one = await make_org("one")
    async with context(actor=SYSTEM, org=one):
        await cache.set("t", {"total": Decimal("1.10")}, ttl=60, tags=(Order,))
        assert await cache.get("t") == {"total": "1.10"}


async def test_a_slow_invalidation_never_fails_a_committed_action_past_its_deadline():
    """The deadline (or a cancellation) arriving while the cache is told about a commit does not turn the
    committed action into a failure: it returns, and is audited once, as succeeded."""
    import asyncio

    from bast.audit import AuditEntry
    from bast.cache.store import MemoryStore

    class Slow(MemoryStore):
        async def set_many(self, items: object, *, ttl: float) -> None:
            await asyncio.sleep(30)  # far past the deadline, which itself leaves room for a loaded machine

    one = await make_org("one")
    runtime = get_hooks().cache
    assert runtime is not None
    runtime.stores = {"memory": Slow()}  # pyright: ignore[reportAttributeAccessIssue]
    country = await run_action(
        registry["add_country"], {"name": "Peru", "code": "PE"}, actor=SYSTEM, organization_id=one, via="internal",
        timeout=5,
    )
    assert country.code == "PE"
    async with context(actor=SYSTEM, org=None):
        assert await Country.query().count() == 1
        entries = [e for e in await AuditEntry.query().get() if e.action == "add_country"]
    assert [e.outcome for e in entries] == ["succeeded"]


async def test_an_actions_declared_tags_are_invalidated_on_every_commit_of_its_context():
    """A job's `chunks` loop commits its context more than once: the tags its action declares in `invalidates`
    go at each commit, not only the first, or a reader re-caching them from partial data keeps them past the end."""
    from bast._context import invalidate_committed

    async with context(actor=SYSTEM, org=None) as ctx:
        pass
    ctx.declared_invalidates = frozenset({("-", "imports")})
    for _ in range(2):  # a chunk's commit, then the next one (or the job's own)
        await remember_in(None, "imports", ("imports",))
        assert await invalidate_committed(ctx) is False
        assert await cached_in(None, "imports") is None
