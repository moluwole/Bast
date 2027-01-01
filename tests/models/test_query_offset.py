"""`Query.offset(n)` (17tnw2btzez): skip `n` rows of `get()`, `first()` and `count()`, scoped like the rest."""

from decimal import Decimal

import pytest

from bast._context import context, system
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput
from bast.models.aggregate import Count
from bast.organizations import Organization
from tests.support.shop_models import Customer, Order

SYSTEM = system("test")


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


async def test_offset_skips_rows_of_get_in_the_query_order(database: Database) -> None:
    org = await make_org("one")
    ids = await make_orders(org, 5)
    async with context(actor=SYSTEM, org=org):
        assert [o.id for o in await Order.query().offset(2).get()] == ids[2:]
        assert [o.id for o in await Order.query().order_by("-total").offset(1).limit(2).get()] == [ids[3], ids[2]]
        assert [o.id for o in await Order.query().offset(5).get()] == []


async def test_offset_is_kept_by_every_builder_method(database: Database) -> None:
    org = await make_org("one")
    ids = await make_orders(org, 5)
    async with context(actor=SYSTEM, org=org):
        query = Order.query().offset(1)
        assert [o.id for o in await query.where(total__gte=Decimal("0")).get()] == ids[1:]
        assert [o.id for o in await query.order_by("total").get()] == ids[1:]
        assert [o.id for o in await query.limit(2).get()] == ids[1:3]
        assert [o.id for o in await Order.query().limit(2).offset(1).get()] == ids[1:3]


async def test_first_and_count_honour_the_offset(database: Database) -> None:
    org = await make_org("one")
    ids = await make_orders(org, 5)
    async with context(actor=SYSTEM, org=org):
        first = await Order.query().offset(3).first()
        assert first is not None and first.id == ids[3]
        assert await Order.query().offset(3).count() == 2
        assert await Order.query().offset(1).limit(2).count() == 2
        assert await Order.query().offset(9).count() == 0


async def test_offset_counts_only_the_organization_rows(database: Database) -> None:
    one, two = await make_org("one"), await make_org("two")
    await make_orders(one, 3)
    theirs = await make_orders(two, 4)
    async with context(actor=SYSTEM, org=two):
        assert [o.id for o in await Order.query().offset(1).get()] == theirs[1:]
    async with context(actor=SYSTEM, org=one):
        assert await Order.query().offset(1).count() == 2


async def test_paginate_ignores_the_offset(database: Database) -> None:
    org = await make_org("one")
    ids = await make_orders(org, 3)
    async with context(actor=SYSTEM, org=org):
        page = await Order.query().offset(2).paginate(first=10)
        assert [o.id for o in page.items] == ids


@pytest.mark.parametrize("bad", [-1, True, 1.5, "2"])
def test_a_bad_offset_is_refused_as_invalid_input(bad: object) -> None:
    with pytest.raises(InvalidInput) as raised:
        Order.query().offset(bad)  # pyright: ignore[reportArgumentType]
    assert raised.value.details == {"offset": [{"code": "must_be_non_negative", "message": "Must be a non-negative integer"}]}


def test_an_offset_past_bigint_is_refused() -> None:
    with pytest.raises(InvalidInput) as raised:
        Order.query().offset(2**63)
    assert raised.value.details == {"offset": [{"code": "above_maximum", "message": f"At most {2**63 - 1}"}]}


async def test_update_and_aggregate_refuse_an_offset(database: Database) -> None:
    org = await make_org("one")
    await make_orders(org, 2)
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(ConfigurationError, match="offset"):
            await Order.query().offset(1).update(status="approved")
        with pytest.raises(ConfigurationError, match="offset"):
            Order.query().offset(1).aggregate(n=Count())
