"""The query API and persistence: every call needs a context and is scoped to its organization."""

import base64
import json
from decimal import Decimal

import pytest
from sqlalchemy import event, insert, select

from bast._context import context, system
from bast.database import Database
from bast.errors import (
    InvalidInput,
    MissingContextError,
    NotFound,
    PolicyDenied,
    RelationNotLoaded,
)
from bast.models.query import Page, Query
from bast.settings import Settings
from bast.organizations import Organization
from tests.support.shop_models import Announcement, Country, Customer, Order, OrderItem

SYSTEM = system("test")


async def make_org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=slug.title(), slug=slug)
        await org.save()
        return org.id


async def make_customer(org_id: int, name: str = "Ada", nickname: str | None = None) -> int:
    async with context(actor=SYSTEM, org=org_id):
        customer = Customer(name=name, email=f"{name.lower()}@example.com", nickname=nickname)
        await customer.save()
        return customer.id


async def make_orders(org_id: int, totals: list[str]) -> list[int]:
    customer_id = await make_customer(org_id)
    async with context(actor=SYSTEM, org=org_id):
        ids: list[int] = []
        for total in totals:
            order = Order(customer_id=customer_id, total=Decimal(total))
            await order.save()
            ids.append(order.id)
        return ids


# --- context is mandatory ----------------------------------------------------------------------


async def test_query_without_context_raises(database: Database) -> None:
    with pytest.raises(MissingContextError):
        await Order.query().get()
    with pytest.raises(MissingContextError):
        await Order.find(1)
    with pytest.raises(MissingContextError):
        await Order(customer_id=1, total=Decimal("1")).save()
    with pytest.raises(MissingContextError):
        await Order(customer_id=1, total=Decimal("1")).delete()


# --- organization scope ------------------------------------------------------------------------


async def test_org_scoping(database: Database) -> None:
    org1, org2 = await make_org("one"), await make_org("two")
    (in_org1,) = await make_orders(org1, ["5"])
    (in_org2,) = await make_orders(org2, ["7"])

    async with context(actor=SYSTEM, org=org1):
        assert await Order.query().count() == 1
        assert await Order.find(in_org2) is None
        assert [o.id for o in await Order.query().get()] == [in_org1]
        found = await Order.find(in_org1)
        assert found is not None and found.id == in_org1
        with pytest.raises(NotFound):
            await Order.find_or_fail(in_org2)
        # Explicitly filtering on another organization cannot widen the scope.
        assert await Order.where(organization_id=org2).count() == 0


async def test_find_by_id_is_one_scoped_lookup_without_ordering(database: Database) -> None:
    """`find` / `find_or_fail` look a record up by id: the organization filter (and any scope) as
    for every query, at most one row, and no ORDER BY (ids are unique, so there is nothing to order)."""
    org1, org2 = await make_org("one"), await make_org("two")
    (in_org1,) = await make_orders(org1, ["5"])
    (in_org2,) = await make_orders(org2, ["7"])
    statements: list[str] = []

    def record(conn: object, cursor: object, statement: str, *rest: object) -> None:
        statements.append(statement)

    event.listen(database.engine.sync_engine, "before_cursor_execute", record)
    try:
        async with context(actor=SYSTEM, org=org1):
            found = await Order.find(in_org1)
            assert found is not None and found.id == in_org1
            with pytest.raises(NotFound, match="^Order not found$"):
                await Order.find_or_fail(in_org2)
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", record)
    lookups = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    assert len(lookups) == 2
    mssql = database.engine.dialect.name == "mssql"
    for sql in lookups:
        upper = sql.upper()
        # At most one row: SQL Server's TOP 1, LIMIT everywhere else.
        one_row = upper.lstrip().startswith("SELECT TOP") if mssql else "LIMIT" in upper
        assert "organization_id" in sql and one_row and "ORDER BY" not in upper, sql


async def test_flush_checks_still_run_with_organizations(database: Database) -> None:
    """With `organizations` on the flush keeps checking tenancy: an order may not point at another
    organization's customer."""
    from bast.models import registry

    assert registry.has_tenants()
    org1, org2 = await make_org("one"), await make_org("two")
    foreign = await make_customer(org2)
    async with context(actor=SYSTEM, org=org1):
        with pytest.raises(InvalidInput):
            await Order(customer_id=foreign, total=Decimal("1")).save()


async def test_tenant_query_without_organization_matches_nothing(database: Database) -> None:
    org1 = await make_org("one")
    await make_orders(org1, ["5"])
    async with context(actor=SYSTEM, org=None):
        assert await Order.query().count() == 0
        assert await Order.query().get() == []


async def test_global_models_are_not_org_scoped(database: Database) -> None:
    org1, org2 = await make_org("one"), await make_org("two")
    async with context(actor=SYSTEM, org=org1):
        await Country(name="Nigeria", code="NG").save()
    async with context(actor=SYSTEM, org=org2):
        await Country(name="Ghana", code="GH").save()
    async with context(actor=SYSTEM, org=None):
        assert sorted(c.code for c in await Country.query().get()) == ["GH", "NG"]


async def test_save_sets_organization_from_context(database: Database) -> None:
    org1 = await make_org("one")
    customer_id = await make_customer(org1)
    async with context(actor=SYSTEM, org=org1):
        order = Order(customer_id=customer_id, total=Decimal("3.50"))
        await order.save()
        assert order.organization_id == org1  # pyright: ignore[reportAttributeAccessIssue]
        assert order.id is not None
        assert order.created_at is not None
    async with context(actor=SYSTEM, org=org1):
        loaded = await Order.find_or_fail(order.id)
        assert loaded.total == Decimal("3.50")
        assert loaded.status == "pending"


async def test_save_tenant_model_without_organization_is_denied(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(PolicyDenied):
            await Customer(name="Ada", email="ada@example.com").save()


async def test_save_and_delete_of_other_org_instance_are_denied(database: Database) -> None:
    org1, org2 = await make_org("one"), await make_org("two")
    customer2 = await make_customer(org2)
    async with context(actor=SYSTEM, org=org1):
        manual = Customer(name="Eve", email="eve@example.com", organization_id=org2)
        with pytest.raises(PolicyDenied):
            await manual.save()
        with pytest.raises(PolicyDenied):
            await manual.delete()
    async with context(actor=SYSTEM, org=org2):
        loaded = await Customer.find_or_fail(customer2)
    # A record loaded in org 2 cannot be saved, moved or deleted from org 1.
    async with context(actor=SYSTEM, org=org1):
        with pytest.raises(PolicyDenied):
            await loaded.save()
        loaded.organization_id = org1
        with pytest.raises(PolicyDenied):
            await loaded.save()
        with pytest.raises(PolicyDenied):
            await loaded.delete()
    async with context(actor=SYSTEM, org=org2):
        assert await Customer.query().count() == 1


async def test_organization_id_cannot_be_changed(database: Database) -> None:
    org1, org2 = await make_org("one"), await make_org("two")
    customer1 = await make_customer(org1)
    async with context(actor=SYSTEM, org=org1):
        customer = await Customer.find_or_fail(customer1)
        customer.organization_id = org2
        with pytest.raises(PolicyDenied):
            await customer.save()


async def test_save_rejects_cross_org_reference(database: Database) -> None:
    org1, org2 = await make_org("one"), await make_org("two")
    other_customer = await make_customer(org2)
    own_customer = await make_customer(org1)
    async with context(actor=SYSTEM, org=org1):
        with pytest.raises(InvalidInput) as raised:
            await Order(customer_id=other_customer, total=Decimal("1")).save()
        assert raised.value.details == {"customer_id": [{"code": "not_found", "message": "No Customer with this id"}]}
        with pytest.raises(InvalidInput):
            await Order(customer_id=987_654, total=Decimal("1")).save()
        for bad_id in [10**30, "1", True]:
            with pytest.raises(InvalidInput):
                await Order(customer_id=bad_id, total=Decimal("1")).save()
    async with context(actor=SYSTEM, org=org1):
        order = Order(customer_id=own_customer, total=Decimal("1"))
        await order.save()
        order.customer_id = other_customer
        with pytest.raises(InvalidInput):
            await order.save()
        assert order.customer_id == own_customer  # the refused change is taken back
    async with context(actor=SYSTEM, org=org1):
        orders = await Order.query().get()
        assert [(o.id, o.customer_id) for o in orders] == [(order.id, own_customer)]


async def test_save_updates_and_delete_removes(database: Database) -> None:
    org1 = await make_org("one")
    (order_id,) = await make_orders(org1, ["5"])
    async with context(actor=SYSTEM, org=org1):
        order = await Order.find_or_fail(order_id)
        order.status = "approved"
        await order.save()
    async with context(actor=SYSTEM, org=org1):
        order = await Order.find_or_fail(order_id)
        assert order.status == "approved"
        await order.delete()
    async with context(actor=SYSTEM, org=org1):
        assert await Order.find(order_id) is None


async def test_delete_of_unsaved_instance_is_invalid(database: Database) -> None:
    org1 = await make_org("one")
    async with context(actor=SYSTEM, org=org1):
        with pytest.raises(InvalidInput):
            await Customer(name="Ada", email="ada@example.com").delete()


async def test_constraint_violation_is_invalid_input(database: Database) -> None:
    org1 = await make_org("one")
    with pytest.raises(InvalidInput):  # the failed save fails (and rolls back) the whole context
        async with context(actor=SYSTEM, org=None):
            await Organization(name="Dup", slug="one").save()
    async with context(actor=SYSTEM, org=org1):
        assert await Organization.where(slug="one").count() == 1


# --- filters, ordering, limits ------------------------------------------------------------------


async def test_filters_and_ordering(database: Database) -> None:
    org1 = await make_org("one")
    ids = await make_orders(org1, ["5", "10", "25", "15"])
    async with context(actor=SYSTEM, org=org1):
        result = await Order.where(total__gte=Decimal("10")).order_by("-total").get()
        assert [o.id for o in result] == [ids[2], ids[3], ids[1]]
        assert [o.id for o in await Order.where(total__gt=Decimal("10")).order_by("total").get()] == [
            ids[3],
            ids[2],
        ]
        assert await Order.where(total__lt=Decimal("10")).count() == 1
        assert await Order.where(total__lte=Decimal("10")).count() == 2
        assert await Order.where(id__in=[ids[0], ids[2]]).count() == 2
        assert await Order.where(id__in=[]).count() == 0
        assert await Order.where(total=Decimal("25")).count() == 1
        assert await Order.where(status="pending").where(total__gte=Decimal("15")).count() == 2
        first = await Order.query().order_by("-total").first()
        assert first is not None and first.id == ids[2]
        assert [o.id for o in await Order.query().order_by("id").limit(2).get()] == ids[:2]
        assert await Order.query().limit(2).count() == 2


async def test_string_and_null_lookups(database: Database) -> None:
    org1 = await make_org("one")
    await make_customer(org1, "Ada", nickname="ace")
    await make_customer(org1, "Grace")
    await make_customer(org1, "Ad%_x")
    async with context(actor=SYSTEM, org=org1):
        assert await Customer.where(name__contains="Ad").count() == 2
        assert await Customer.where(name__contains="%").count() == 1  # wildcards are literal
        assert await Customer.where(nickname__isnull=True).count() == 2
        assert await Customer.where(nickname__isnull=False).count() == 1
        assert await Customer.where(nickname=None).count() == 2


async def test_unknown_field_or_lookup_is_invalid_input(database: Database) -> None:
    org1 = await make_org("one")
    async with context(actor=SYSTEM, org=org1):
        with pytest.raises(InvalidInput):
            Order.where(nope=1)
        with pytest.raises(InvalidInput):
            Order.where(total__between=1)
        with pytest.raises(InvalidInput):
            Order.query().order_by("-nope")
        with pytest.raises(InvalidInput):
            Order.where(items=1)  # has-many relations are not filterable columns
        with pytest.raises(InvalidInput):
            Order.query().limit(-1)


async def test_query_is_an_immutable_builder(database: Database) -> None:
    org1 = await make_org("one")
    await make_orders(org1, ["1", "2", "3"])
    base: Query[Order] = Order.query()  # building a query needs no context; running it does
    narrowed = base.where(total__gte=Decimal("2")).order_by("-total").limit(1)
    assert narrowed is not base
    async with context(actor=SYSTEM, org=org1):
        assert await base.count() == 3
        assert await narrowed.count() == 1
        assert len(await base.get()) == 3


# --- pagination ---------------------------------------------------------------------------------


def _decode(cursor: str) -> object:
    return json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))


async def test_paginate_cursor_roundtrip(database: Database) -> None:
    org1 = await make_org("one")
    ids = await make_orders(org1, [str(n) for n in range(30)])
    async with context(actor=SYSTEM, org=org1):
        page: Page[Order] = await Order.query().paginate(first=25)
        assert [o.id for o in page.items] == ids[:25]
        assert page.next_cursor is not None
        assert _decode(page.next_cursor) == {"id": ids[24]}
        second = await Order.query().paginate(first=25, after=page.next_cursor)
        assert [o.id for o in second.items] == ids[25:]
        assert second.next_cursor is None


async def test_paginate_default_page_size(database: Database) -> None:
    org1 = await make_org("one")
    await make_orders(org1, [str(n) for n in range(27)])
    async with context(actor=SYSTEM, org=org1):
        page = await Order.query().paginate()
        assert len(page.items) == 25
        assert page.next_cursor is not None


async def test_paginate_exact_page_has_no_next_cursor(database: Database) -> None:
    org1 = await make_org("one")
    await make_orders(org1, ["1", "2"])
    async with context(actor=SYSTEM, org=org1):
        page = await Order.query().paginate(first=2)
        assert len(page.items) == 2
        assert page.next_cursor is None


async def test_paginate_clamps_page_size(database: Database) -> None:
    org1 = await make_org("one")
    await make_orders(org1, [str(n) for n in range(105)])
    async with context(actor=SYSTEM, org=org1):
        page = await Order.query().paginate(first=1000)
        assert len(page.items) == 100
        with pytest.raises(InvalidInput):
            await Order.query().paginate(first=0)


async def test_paginate_with_ordering_walks_every_row_once(database: Database) -> None:
    org1 = await make_org("one")
    totals = ["5", "1", "5", "3", "9", "1", "5", "7", "3", "9", "2", "5", "8"]
    ids = await make_orders(org1, totals)
    expected = [i for _, i in sorted(zip(totals, ids, strict=True), key=lambda p: (-Decimal(p[0]), p[1]))]
    async with context(actor=SYSTEM, org=org1):
        seen: list[int] = []
        cursor: str | None = None
        while True:
            page = await Order.where(total__gte=Decimal("0")).order_by("-total").paginate(first=4, after=cursor)
            seen.extend(o.id for o in page.items)
            cursor = page.next_cursor
            if cursor is None:
                break
        assert seen == expected


async def test_paginate_with_nullable_ordering(database: Database) -> None:
    org1 = await make_org("one")
    names = ["b", None, "a", None, "c", "a", None]
    created = [await make_customer(org1, f"C{n}", nickname=name) for n, name in enumerate(names)]
    for order in (("nickname",), ("-nickname",)):
        async with context(actor=SYSTEM, org=org1):
            everything = [c.id for c in await Customer.query().order_by(*order).get()]
            assert sorted(everything) == sorted(created)
            seen: list[int] = []
            cursor: str | None = None
            while True:
                page = await Customer.query().order_by(*order).paginate(first=2, after=cursor)
                seen.extend(c.id for c in page.items)
                cursor = page.next_cursor
                if cursor is None:
                    break
            assert seen == everything
            # Nulls sort last in both directions.
            tail = [c.nickname for c in await Customer.query().order_by(*order).get()][-3:]
            assert tail == [None, None, None]


async def test_invalid_cursor_raises_invalid_input(database: Database) -> None:
    org1 = await make_org("one")
    await make_orders(org1, ["1", "2", "3"])
    encode = lambda value: base64.urlsafe_b64encode(json.dumps(value).encode()).decode()  # noqa: E731
    async with context(actor=SYSTEM, org=org1):
        for bad in [
            "not a cursor!",
            "",
            encode([1]),
            encode({"id": "x"}),
            encode({"nope": 1}),
            encode({"id": 1, "v": ["5"]}),  # values for an ordering the query does not have
            base64.urlsafe_b64encode(b"[" * 20_000 + b"]" * 20_000).decode(),  # `json` would recurse on it
            base64.urlsafe_b64encode(json.dumps({"id": 1}).encode("utf-16")).decode(),  # `json` takes UTF-16
        ]:
            with pytest.raises(InvalidInput):
                await Order.query().paginate(first=1, after=bad)
        ordered = Order.query().order_by("-total")
        with pytest.raises(InvalidInput):
            await ordered.paginate(first=1, after=encode({"id": 1}))
        with pytest.raises(InvalidInput):
            await ordered.paginate(first=1, after=encode({"id": 1, "v": ["not a number"]}))


# --- relations ----------------------------------------------------------------------------------


async def test_related_is_scoped(database: Database) -> None:
    org1, org2 = await make_org("one"), await make_org("two")
    (order_id,) = await make_orders(org1, ["5"])
    async with context(actor=SYSTEM, org=org1):
        await OrderItem(order_id=order_id, sku="A", quantity=1, unit_price=Decimal("5")).save()
    async with context(actor=SYSTEM, org=None) as ctx:
        # A foreign row pointing at the org-1 order, planted behind Bast's back (a Core insert:
        # the ORM flush checks would refuse it).
        await ctx.session.execute(
            insert(OrderItem.__table__).values(
                order_id=order_id, sku="X", quantity=1, unit_price=Decimal("1"), organization_id=org2
            )
        )
    async with context(actor=SYSTEM, org=org1):
        order = await Order.find_or_fail(order_id)
        items = await order.related("items")
        assert [i.sku for i in items] == ["A"]
        customer = await order.related("customer")
        assert isinstance(customer, Customer)
        assert customer.id == order.customer_id
        assert await items[0].related("order") is not None
        with pytest.raises(InvalidInput):
            await order.related("nope")


async def test_related_has_many_is_capped_at_max_page_size(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "max_page_size", 3)
    org1 = await make_org("one")
    (order_id,) = await make_orders(org1, ["5"])
    async with context(actor=SYSTEM, org=org1):
        for sku in "EDCBA":
            await OrderItem(order_id=order_id, sku=sku, quantity=1, unit_price=Decimal("1")).save()
        order = await Order.find_or_fail(order_id)
        items = await order.related("items")
    assert [i.sku for i in items] == ["E", "D", "C"]  # the first max_page_size, by id


async def test_unloaded_relation_attribute_raises_bast_error(database: Database) -> None:
    org1 = await make_org("one")
    (order_id,) = await make_orders(org1, ["5"])
    async with context(actor=SYSTEM, org=org1):
        order = await Order.find_or_fail(order_id)
        with pytest.raises(RelationNotLoaded, match=r'await obj\.related\("customer"\)'):
            _ = order.customer
        with pytest.raises(RelationNotLoaded, match=r'related\("items"\)'):
            _ = order.items


async def test_assigning_related_instance_is_checked(database: Database) -> None:
    org1, org2 = await make_org("one"), await make_org("two")
    own = await make_customer(org1)
    other = await make_customer(org2)
    async with context(actor=SYSTEM, org=org2):
        foreign = await Customer.find_or_fail(other)
    async with context(actor=SYSTEM, org=org1):
        customer = await Customer.find_or_fail(own)
        order = Order(customer=customer, total=Decimal("1"))
        await order.save()
        assert order.customer_id == own
        # An unsaved instance is inserted with the order, under the same flush checks.
        cascaded = Order(customer=Customer(name="New", email="n@example.com"), total=Decimal("1"))
        await cascaded.save()
        with pytest.raises(InvalidInput):  # an instance from another organization is refused
            await Order(customer=foreign, total=Decimal("1")).save()
    async with context(actor=SYSTEM, org=org1):
        new_customer = await Customer.find_or_fail(cascaded.customer_id)
        assert new_customer.organization_id == org1
        assert await Order.query().count() == 2  # the refused order was not written


@pytest.mark.parametrize("ordering", ["created_at", "-created_at"])
async def test_paginate_by_timestamp(database: Database, ordering: str) -> None:
    org1 = await make_org("one")
    ids = await make_orders(org1, [str(n) for n in range(7)])
    expected = ids if ordering == "created_at" else ids[::-1]
    async with context(actor=SYSTEM, org=org1):
        seen: list[int] = []
        cursor: str | None = None
        while True:
            page = await Order.query().order_by(ordering).paginate(first=2, after=cursor)
            seen.extend(o.id for o in page.items)
            cursor = page.next_cursor
            if cursor is None:
                break
        assert seen == expected



# --- the flush boundary (ruling R10) ------------------------------------------------------------


async def _org_of_customer(customer_id: int) -> int | None:
    async with context(actor=SYSTEM, org=None) as ctx:
        table = Customer.__table__
        return await ctx.session.scalar(select(table.c.organization_id).where(table.c.id == customer_id))


async def test_org_move_without_save_is_refused_at_commit(database: Database) -> None:
    org1, org2 = await make_org("one"), await make_org("two")
    customer1 = await make_customer(org1)
    with pytest.raises(PolicyDenied):
        async with context(actor=SYSTEM, org=org1):
            customer = await Customer.find_or_fail(customer1)
            customer.organization_id = org2  # no save(): the commit's flush is checked too
    assert await _org_of_customer(customer1) == org1
    async with context(actor=SYSTEM, org=org2):
        assert await Customer.query().count() == 0


async def test_org_move_is_refused_at_autoflush(database: Database) -> None:
    org1, org2 = await make_org("one"), await make_org("two")
    customer1 = await make_customer(org1)
    with pytest.raises(PolicyDenied):
        async with context(actor=SYSTEM, org=org1):
            customer = await Customer.find_or_fail(customer1)
            customer.organization_id = org2
            await Order.query().count()  # autoflushes the dirty customer
    assert await _org_of_customer(customer1) == org1


async def test_cross_org_reference_without_save_is_refused(database: Database) -> None:
    org1, org2 = await make_org("one"), await make_org("two")
    other = await make_customer(org2)
    (order_id,) = await make_orders(org1, ["5"])
    with pytest.raises(InvalidInput):
        async with context(actor=SYSTEM, org=org1):
            order = await Order.find_or_fail(order_id)
            order.customer_id = other
    async with context(actor=SYSTEM, org=org1):
        assert (await Order.find_or_fail(order_id)).customer_id != other


async def test_refused_save_leaves_the_context_usable(database: Database) -> None:
    org1, org2 = await make_org("one"), await make_org("two")
    other = await make_customer(org2)
    own = await make_customer(org1)
    async with context(actor=SYSTEM, org=org1):
        with pytest.raises(InvalidInput):
            await Order(customer_id=other, total=Decimal("1")).save()
        with pytest.raises(PolicyDenied):
            await Customer(name="Eve", email="eve@example.com", organization_id=org2).save()
        await Order(customer_id=own, total=Decimal("2")).save()  # the context still commits
    async with context(actor=SYSTEM, org=org1):
        assert [o.total for o in await Order.query().get()] == [Decimal("2.00")]
    async with context(actor=SYSTEM, org=org2):
        assert await Customer.query().count() == 1


async def test_direct_session_writes_are_checked(database: Database) -> None:
    org1 = await make_org("one")
    with pytest.raises(PolicyDenied):
        async with context(actor=SYSTEM, org=None) as ctx:
            ctx.session.add(Customer(name="Ada", email="ada@example.com", organization_id=org1))
    async with context(actor=SYSTEM, org=org1) as ctx:
        ctx.session.add(Customer(name="Ada", email="ada@example.com"))  # takes the context's org
    async with context(actor=SYSTEM, org=org1):
        assert await Customer.query().count() == 1


async def test_global_model_reference_to_tenant_model(database: Database) -> None:
    org1, org2 = await make_org("one"), await make_org("two")
    own = await make_customer(org1)
    other = await make_customer(org2)
    async with context(actor=SYSTEM, org=org1):
        await Announcement(title="Hello", author_id=own).save()
        with pytest.raises(InvalidInput) as raised:
            await Announcement(title="Foreign", author_id=other).save()
        assert raised.value.details == {"author_id": [{"code": "not_found", "message": "No Customer with this id"}]}
    async with context(actor=SYSTEM, org=None):
        await Announcement(title="Anonymous", author_id=None).save()
        with pytest.raises(PolicyDenied, match="requires an organization context"):
            await Announcement(title="No org", author_id=own).save()
    async with context(actor=SYSTEM, org=None):
        assert sorted(a.title for a in await Announcement.query().get()) == ["Anonymous", "Hello"]


# --- untrusted query values ---------------------------------------------------------------------


async def test_filter_values_are_validated(database: Database) -> None:
    org1 = await make_org("one")
    await make_orders(org1, ["5", "15"])
    async with context(actor=SYSTEM, org=org1):
        for bad in [
            {"total__gte": "abc"},
            {"id": "x"},
            {"id": 10**30},
            {"id": True},
            {"created_at__gt": "nope"},
            {"total__in": [object()]},
            {"total__in": ["1", "abc"]},
            {"total__gte": float("nan")},
            {"status__gt": 5},
        ]:
            with pytest.raises(InvalidInput):
                Order.where(**bad)
        # Text forms of numbers and dates are accepted, as query strings carry them.
        assert await Order.where(total__gte="10").count() == 1
        assert await Order.where(id__in=["1", "2"]).count() == 2
        assert await Order.where(created_at__gt="2000-01-01T00:00:00+00:00").count() == 2


async def test_cursor_id_out_of_range_is_invalid(database: Database) -> None:
    org1 = await make_org("one")
    await make_orders(org1, ["1", "2"])
    encode = lambda value: base64.urlsafe_b64encode(json.dumps(value).encode()).decode()  # noqa: E731
    async with context(actor=SYSTEM, org=org1):
        with pytest.raises(InvalidInput):
            await Order.query().paginate(first=1, after=encode({"id": 10**30}))
        with pytest.raises(InvalidInput):
            await Order.query().order_by("total").paginate(first=1, after=encode({"id": 1, "v": [10**400]}))


async def _customer_of_order(order_id: int) -> int | None:
    async with context(actor=SYSTEM, org=None) as ctx:
        table = Order.__table__
        return await ctx.session.scalar(select(table.c.customer_id).where(table.c.id == order_id))


async def _order_holding_customer(org_id: int, customer_id: int) -> tuple[Order, int]:
    customer = await Customer.find_or_fail(customer_id)
    order = Order(customer=customer, total=Decimal("1"))
    await order.save()
    return order, order.id


async def test_changed_fk_column_beside_held_relation_is_checked_on_save(database: Database) -> None:
    org1, org2 = await make_org("one"), await make_org("two")
    own, other = await make_customer(org1), await make_customer(org2)
    async with context(actor=SYSTEM, org=org1):
        order, order_id = await _order_holding_customer(org1, own)
        order.customer_id = other  # the held `customer` is unchanged, so the column is what is written
        with pytest.raises(InvalidInput):
            await order.save()
    assert await _customer_of_order(order_id) == own


async def test_changed_fk_column_beside_held_relation_is_checked_at_commit(database: Database) -> None:
    org1, org2 = await make_org("one"), await make_org("two")
    own, other = await make_customer(org1), await make_customer(org2)
    order_id = 0
    with pytest.raises(InvalidInput):
        async with context(actor=SYSTEM, org=org1):
            order, order_id = await _order_holding_customer(org1, own)
            order.customer_id = other  # no save(): the commit's flush is checked
    assert await _customer_of_order(order_id) is None  # the whole context rolled back


async def test_reassigned_relation_to_foreign_instance_is_checked(database: Database) -> None:
    org1, org2 = await make_org("one"), await make_org("two")
    own, other = await make_customer(org1), await make_customer(org2)
    async with context(actor=SYSTEM, org=org2):
        foreign = await Customer.find_or_fail(other)
    async with context(actor=SYSTEM, org=org1):
        order, order_id = await _order_holding_customer(org1, own)
        order.customer = foreign  # the column is untouched; the relation's id is what is written
        with pytest.raises(InvalidInput):
            await order.save()
    assert await _customer_of_order(order_id) == own
    with pytest.raises(InvalidInput):
        async with context(actor=SYSTEM, org=org1):
            order = await Order.find_or_fail(order_id)
            order.customer = foreign  # no save()
    assert await _customer_of_order(order_id) == own


async def test_conflicting_fk_column_and_relation_are_rejected(database: Database) -> None:
    org1 = await make_org("one")
    first, second = await make_customer(org1, "Ada"), await make_customer(org1, "Grace")
    async with context(actor=SYSTEM, org=org1):
        customer = await Customer.find_or_fail(first)
        with pytest.raises(InvalidInput, match="disagree") as refused:
            await Order(customer=customer, customer_id=second, total=Decimal("1")).save()
    assert refused.value.details == {"customer_id": [{"code": "relation_mismatch", "message": "Disagrees with customer"}]}


def test_a_json_object_field_is_not_orderable() -> None:
    from typing import Any

    from bast import Model
    from bast.models import registry
    from tests.conftest import ALL_FEATURES

    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Setting(Model):
            data: dict[str, Any]

            class Meta:
                global_model = True

        registry.configure(features=frozenset(ALL_FEATURES))
        with pytest.raises(InvalidInput) as refused:
            Setting.query().order_by("-data")
    registry.configure(features=frozenset(ALL_FEATURES))
    assert refused.value.details == {"data": [{"code": "not_orderable", "message": "Not orderable"}]}


async def test_a_bad_limit_or_page_size_names_the_problem_not_the_number(database: Database) -> None:
    with pytest.raises(InvalidInput) as raised:
        Order.query().limit(-1)
    assert raised.value.details == {"limit": [{"code": "must_be_non_negative", "message": "Must be a non-negative integer"}]}
    org1 = await make_org("one")
    async with context(actor=SYSTEM, org=org1):
        with pytest.raises(InvalidInput) as raised:
            await Order.query().paginate(first=0)
    assert raised.value.details == {"first": [{"code": "must_be_positive", "message": "Must be a positive integer"}]}
