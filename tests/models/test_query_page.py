"""`Query.page(number, size)` (17tnw2btzez): a numbered page with its total, an `OffsetPage`, scoped like `get()`."""

from decimal import Decimal

import pytest

import bast
from bast._context import Actor, context, system
from bast.database import Database
from bast.errors import InvalidInput
from bast.models.query import OffsetPage, Query
from bast.organizations import Organization
from bast.policies import scope
from bast.settings import Settings
from tests.support.shop_models import Customer, Order

SYSTEM = system("test")
BIGINT_MAX = 2**63 - 1


async def make_org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=slug.title(), slug=slug)
        await org.save()
        return org.id


async def make_orders(org_id: int, count: int) -> list[int]:
    async with context(actor=SYSTEM, org=org_id):
        customer = Customer(name="Ada", email="ada@example.com")
        await customer.save()
        ids: list[int] = []
        for n in range(count):
            order = Order(customer_id=customer.id, total=Decimal(n))
            await order.save()
            ids.append(order.id)
        return ids


def test_offset_page_is_exported() -> None:
    assert bast.OffsetPage is OffsetPage


async def test_page_two_of_sixty_holds_rows_26_to_50_and_the_total(database: Database) -> None:
    org = await make_org("one")
    ids = await make_orders(org, 60)
    async with context(actor=SYSTEM, org=org):
        page = await Order.query().page(number=2, size=25)
    assert isinstance(page, OffsetPage)
    assert [o.id for o in page.items] == ids[25:50]
    assert (page.total_count, page.page, page.page_size, page.has_next_page) == (60, 2, 25, True)


async def test_the_last_page_and_a_page_past_it(database: Database) -> None:
    org = await make_org("one")
    ids = await make_orders(org, 60)
    async with context(actor=SYSTEM, org=org):
        last = await Order.query().page(number=3, size=25)
        past = await Order.query().page(number=4, size=25)
        exact = await Order.query().page(number=3, size=20)
    assert [o.id for o in last.items] == ids[50:]
    assert (last.total_count, last.has_next_page) == (60, False)
    assert (past.items, past.total_count, past.page, past.has_next_page) == ([], 60, 4, False)
    assert (len(exact.items), exact.has_next_page) == (20, False)


async def test_page_defaults_to_the_first_page_of_default_page_size(database: Database) -> None:
    org = await make_org("one")
    ids = await make_orders(org, 30)
    async with context(actor=SYSTEM, org=org):
        page = await Order.query().page()
    assert [o.id for o in page.items] == ids[:25]
    assert (page.page, page.page_size, page.has_next_page) == (1, 25, True)


async def test_an_empty_query_answers_an_empty_first_page(database: Database) -> None:
    org = await make_org("one")
    async with context(actor=SYSTEM, org=org):
        page = await Order.query().page()
    assert (page.items, page.total_count, page.page, page.page_size, page.has_next_page) == ([], 0, 1, 25, False)


async def test_page_follows_the_query_ordering_and_filters(database: Database) -> None:
    org = await make_org("one")
    ids = await make_orders(org, 10)
    async with context(actor=SYSTEM, org=org):
        page = await Order.where(total__gte=Decimal("4")).order_by("-total").page(number=2, size=2)
    assert [o.id for o in page.items] == [ids[7], ids[6]]
    assert (page.total_count, page.has_next_page) == (6, True)


async def test_page_ignores_a_limit_and_offset_already_set(database: Database) -> None:
    org = await make_org("one")
    ids = await make_orders(org, 5)
    async with context(actor=SYSTEM, org=org):
        page = await Order.query().limit(1).offset(3).page(number=1, size=4)
    assert [o.id for o in page.items] == ids[:4]
    assert page.total_count == 5


async def test_page_items_and_total_are_the_organization_rows_only(database: Database) -> None:
    one, two = await make_org("one"), await make_org("two")
    await make_orders(one, 7)
    theirs = await make_orders(two, 3)
    async with context(actor=SYSTEM, org=two):
        page = await Order.query().page(number=1, size=5)
    assert [o.id for o in page.items] == theirs
    assert (page.total_count, page.has_next_page) == (3, False)


async def test_a_tenant_page_without_an_organization_is_empty(database: Database) -> None:
    org = await make_org("one")
    await make_orders(org, 3)
    async with context(actor=SYSTEM, org=None):
        page = await Order.query().page()
    assert (page.items, page.total_count) == ([], 0)


async def test_a_policy_scope_narrows_both_the_items_and_the_total(database: Database) -> None:
    org = await make_org("one")
    ids = await make_orders(org, 10)

    @scope(Order)
    def big_only(actor: Actor, query: Query[Order]) -> Query[Order]:  # pyright: ignore[reportUnusedFunction]
        return query.where(total__gte=Decimal("7"))

    user = Actor(type="user", id="1", roles=frozenset())
    async with context(actor=user, org=org):
        page = await Order.query().page(number=1, size=2)
    assert [o.id for o in page.items] == ids[7:9]
    assert (page.total_count, page.has_next_page) == (3, True)


@pytest.mark.parametrize("bad", [0, -1, True, 1.5, "2"])
async def test_a_bad_page_number_is_refused(database: Database, bad: object) -> None:
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput) as raised:
            await Order.query().page(number=bad)  # pyright: ignore[reportArgumentType]
    assert raised.value.details == {"page": [{"code": "must_be_positive", "message": "Must be a positive integer"}]}


@pytest.mark.parametrize("bad", [0, -5, False, 2.0])
async def test_a_bad_page_size_is_refused(database: Database, bad: object) -> None:
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput) as raised:
            await Order.query().page(size=bad)  # pyright: ignore[reportArgumentType]
    assert raised.value.details == {"page_size": [{"code": "must_be_positive", "message": "Must be a positive integer"}]}


async def test_a_page_size_over_max_page_size_is_refused_not_capped(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput) as raised:
            await Order.query().page(size=101)
        assert (await Order.query().page(size=100)).page_size == 100
    assert raised.value.details == {"page_size": [{"code": "above_maximum", "message": "At most 100 (max_page_size)"}]}


async def test_a_page_whose_offset_passes_bigint_is_refused(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput) as raised:
            await Order.query().page(number=BIGINT_MAX // 25 + 2, size=25)
        assert (await Order.query().page(number=BIGINT_MAX // 25 + 1, size=25)).items == []
    assert raised.value.details == {"page": [{"code": "above_maximum", "message": "The page starts past the most rows a list can skip"}]}


async def test_with_max_page_size_below_the_default_an_unsent_size_is_the_maximum(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "max_page_size", 20)
    org = await make_org("one")
    ids = await make_orders(org, 30)
    async with context(actor=SYSTEM, org=org):
        page = await Order.query().page()
        with pytest.raises(InvalidInput) as raised:
            await Order.query().page(size=21)
    assert ([o.id for o in page.items], page.page_size, page.has_next_page) == (ids[:20], 20, True)
    assert raised.value.details == {"page_size": [{"code": "above_maximum", "message": "At most 20 (max_page_size)"}]}


async def test_pages_by_a_repeated_sort_key_show_every_row_once_in_id_order(database: Database) -> None:
    org = await make_org("one")
    async with context(actor=SYSTEM, org=org):
        customer = Customer(name="Ada", email="ada@example.com")
        await customer.save()
        made = [Order(customer_id=customer.id, total=Decimal(n % 2)) for n in range(8)]
        for order in made:
            await order.save()
        pages = [await Order.query().order_by("-total").page(number=n, size=3) for n in (1, 2, 3)]
    ones = [o.id for o in made if o.total == 1]
    zeros = [o.id for o in made if o.total == 0]
    assert [o.id for page in pages for o in page.items] == ones + zeros
