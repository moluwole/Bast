"""`load_related`: one relation over many records in one scoped statement (per chunk of keys),
with the same answers as `related()` row by row."""

import re
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import event, insert, update
from sqlalchemy.ext.asyncio import AsyncEngine

from bast._context import Actor, context, current_context, system
from bast.database import Database
from bast.errors import InvalidInput
from bast.models import persistence
from bast.models.persistence import load_related
from bast.models.query import Query
from bast.organizations import Organization
from bast.policies import scope
from bast.settings import Settings
from tests.support.caller_counts import count_request_queries
from tests.support.shop_models import Announcement, Customer, Order, OrderItem

SYSTEM = system("test")


async def make_org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=slug.title(), slug=slug)
        await org.save()
        return org.id


async def make_customers(org_id: int, names: list[str], nicknames: dict[str, str] | None = None) -> list[int]:
    nicknames = nicknames or {}
    async with context(actor=SYSTEM, org=org_id):
        ids: list[int] = []
        for name in names:
            customer = Customer(name=name, email=f"{name.lower()}@example.com", nickname=nicknames.get(name))
            await customer.save()
            ids.append(customer.id)
        return ids


async def make_orders(org_id: int, customer_ids: list[int]) -> list[int]:
    async with context(actor=SYSTEM, org=org_id):
        ids: list[int] = []
        for customer_id in customer_ids:
            order = Order(customer_id=customer_id, total=Decimal("1"))
            await order.save()
            ids.append(order.id)
        return ids


async def add_items(org_id: int, order_id: int, skus: str) -> None:
    async with context(actor=SYSTEM, org=org_id):
        for sku in skus:
            await OrderItem(order_id=order_id, sku=sku, quantity=1, unit_price=Decimal("1")).save()


async def load_orders(ids: list[int]) -> list[Order]:
    by_id = {o.id: o for o in await Order.where(id__in=ids).get()}
    return [by_id[i] for i in ids]


@contextmanager
def captured_parameters(engine: AsyncEngine) -> Generator[list[int]]:
    """How many bind parameters each statement run on `engine` while open was sent with."""
    seen: list[int] = []

    def on_statement(_conn: Any, _cursor: Any, _statement: str, parameters: Any, *_: Any) -> None:
        seen.append(len(parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", on_statement)
    try:
        yield seen
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", on_statement)


@contextmanager
def captured_sql(engine: AsyncEngine) -> Generator[list[str]]:
    """The SQL of every statement run on `engine` while open."""
    seen: list[str] = []

    def on_statement(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        seen.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", on_statement)
    try:
        yield seen
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", on_statement)


def bounds_in(sql: str) -> int:
    """How many row limits `sql` sets: `LIMIT n`, or `TOP n` on SQL Server."""
    return len(re.findall(r"\b(?:LIMIT|TOP)\b", sql, flags=re.IGNORECASE))


def ids_of(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, list):
        return [item.id for item in value]  # pyright: ignore[reportUnknownVariableType,reportUnknownMemberType]
    return value.id  # pyright: ignore[reportAttributeAccessIssue,reportUnknownMemberType]


async def test_belongs_to_batch_matches_related(database: Database) -> None:
    org = await make_org("one")
    c1, c2, c3 = await make_customers(org, ["Ada", "Bob", "Cy"])
    order_ids = await make_orders(org, [c1, c2, c1, c3, c2])
    async with context(actor=SYSTEM, org=org):
        orders = await load_orders(order_ids)
        expected = [ids_of(await o.related("customer")) for o in orders]
        with count_request_queries(database.engine) as counts:
            got = await load_related(orders, "customer")
        assert [ids_of(g) for g in got] == expected == [c1, c2, c1, c3, c2]
        assert all(isinstance(g, Customer) for g in got)
    assert counts.statements == 1


async def test_has_many_batch_matches_related(database: Database) -> None:
    org = await make_org("one")
    (c1,) = await make_customers(org, ["Ada"])
    order_ids = await make_orders(org, [c1, c1, c1])
    await add_items(org, order_ids[1], "AB")
    await add_items(org, order_ids[2], "CDE")
    async with context(actor=SYSTEM, org=org):
        orders = await load_orders(order_ids)
        expected = [ids_of(await o.related("items")) for o in orders]
        with count_request_queries(database.engine) as counts:
            got = await load_related(orders, "items")
        assert [ids_of(g) for g in got] == expected
        assert [len(g) for g in got] == [0, 2, 3]
        assert all(isinstance(i, OrderItem) for g in got for i in g)
    assert counts.statements == 1


async def test_has_many_cap_is_per_parent(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "max_page_size", 2)
    org = await make_org("one")
    (c1,) = await make_customers(org, ["Ada"])
    order_ids = await make_orders(org, [c1, c1])
    await add_items(org, order_ids[0], "ABC")
    await add_items(org, order_ids[1], "DE")
    async with context(actor=SYSTEM, org=org):
        orders = await load_orders(order_ids)
        got = await load_related(orders, "items")
    assert [[i.sku for i in g] for g in got] == [["A", "B"], ["D", "E"]]


async def test_batch_respects_org_scope(database: Database) -> None:
    org, other_org = await make_org("one"), await make_org("two")
    own, foreign_customer = (await make_customers(org, ["Ada"]))[0], (await make_customers(other_org, ["Mallory"]))[0]
    smuggled, plain = await make_orders(org, [own, own])
    await add_items(org, plain, "A")
    async with context(actor=SYSTEM, org=org):
        ctx = current_context()
        # Smuggle the other organization's customer onto one order behind the framework's back.
        await ctx.session.execute(
            update(Order.__table__).where(Order.__table__.c.id == smuggled).values(customer_id=foreign_customer)
        )
    async with context(actor=SYSTEM, org=None) as ctx:
        # A foreign item pointing at an org-1 order (Core insert: the flush checks would refuse it).
        await ctx.session.execute(
            insert(OrderItem.__table__).values(
                order_id=plain, sku="X", quantity=1, unit_price=Decimal("1"), organization_id=other_org
            )
        )
    async with context(actor=SYSTEM, org=org):
        orders = await load_orders([smuggled, plain])
        customers = await load_related(orders, "customer")
        items = await load_related(orders, "items")
    assert customers[0] is None
    assert customers[1] is not None and customers[1].id == own
    assert [[i.sku for i in g] for g in items] == [[], ["A"]]


async def test_batch_respects_policy_scope(database: Database) -> None:
    org = await make_org("one")
    vip, plain = await make_customers(org, ["Vip", "Ada"], nicknames={"Vip": "secret"})
    order_ids = await make_orders(org, [vip, plain])

    @scope(Customer)
    def _hide_vips(actor: Actor, query: Query[Customer]) -> Query[Customer]:  # pyright: ignore[reportUnusedFunction]
        return query if "owner" in actor.roles else query.where(nickname__isnull=True)

    viewer = Actor(type="user", id="2", roles=frozenset({"viewer"}))
    async with context(actor=viewer, org=org):
        orders = await load_orders(order_ids)
        got = await load_related(orders, "customer")
    assert got[0] is None
    assert got[1] is not None and got[1].id == plain


async def test_has_many_batch_respects_policy_scope(database: Database) -> None:
    org = await make_org("one")
    (c1,) = await make_customers(org, ["Ada"])
    first, second = await make_orders(org, [c1, c1])
    await add_items(org, first, "ASB")
    await add_items(org, second, "C")

    @scope(OrderItem)
    def _hide_secret(actor: Actor, query: Query[OrderItem]) -> Query[OrderItem]:  # pyright: ignore[reportUnusedFunction]
        return query if "owner" in actor.roles else query.where(sku__in=["A", "B", "C"])

    viewer = Actor(type="user", id="2", roles=frozenset({"viewer"}))
    async with context(actor=viewer, org=org):
        orders = await load_orders([first, second])
        got = await load_related(orders, "items")
    assert [[i.sku for i in g] for g in got] == [["A", "B"], ["C"]]


async def test_batch_chunks_keys(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(persistence, "RELATION_BATCH_CHUNK", 2)
    org = await make_org("one")
    customer_ids = await make_customers(org, ["A", "B", "C", "D", "E"])
    order_ids = await make_orders(org, customer_ids)
    async with context(actor=SYSTEM, org=org):
        orders = await load_orders(order_ids)
        with count_request_queries(database.engine) as counts:
            got = await load_related(orders, "customer")
        assert [ids_of(g) for g in got] == customer_ids
    assert counts.statements == 3


async def test_has_many_bounds_each_parent_in_the_statement(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A parent with many children must not make the database read them all: each parent's rows are
    # cut to the cap inside the statement (one LIMIT per parent), not filtered after ranking them all.
    monkeypatch.setattr(settings, "max_page_size", 2)
    org = await make_org("one")
    (c1,) = await make_customers(org, ["Ada"])
    order_ids = await make_orders(org, [c1, c1, c1])
    await add_items(org, order_ids[0], "ABCDE")
    await add_items(org, order_ids[1], "F")
    await add_items(org, order_ids[2], "GH")
    async with context(actor=SYSTEM, org=org):
        orders = await load_orders(order_ids)
        with captured_sql(database.engine) as statements:
            got = await load_related(orders, "items")
    assert [[i.sku for i in g] for g in got] == [["A", "B"], ["F"], ["G", "H"]]
    assert len(statements) == 1
    (sql,) = statements
    assert bounds_in(sql) == 3
    assert "ROW_NUMBER" not in sql.upper()


async def test_has_many_single_parent_is_one_bounded_select(database: Database) -> None:
    org = await make_org("one")
    (c1,) = await make_customers(org, ["Ada"])
    (order_id,) = await make_orders(org, [c1])
    await add_items(org, order_id, "AB")
    async with context(actor=SYSTEM, org=org):
        orders = await load_orders([order_id])
        with captured_sql(database.engine) as statements:
            got = await load_related(orders, "items")
    assert [[i.sku for i in g] for g in got] == [["A", "B"]]
    assert len(statements) == 1
    (sql,) = statements
    assert bounds_in(sql) == 1
    assert "UNION" not in sql.upper() and "ROW_NUMBER" not in sql.upper()


@pytest.mark.parametrize("parents", [1, 3])
async def test_has_many_rows_keep_their_column_types(database: Database, parents: int) -> None:
    # A single parent (one bounded select) and a chunk (UNION ALL) both load through the same result
    # processing as `related()`: Decimal stays Decimal, a timestamp stays a datetime.
    org = await make_org("one")
    (c1,) = await make_customers(org, ["Ada"])
    order_ids = await make_orders(org, [c1] * parents)
    for order_id in order_ids:
        async with context(actor=SYSTEM, org=org):
            await OrderItem(order_id=order_id, sku="A", quantity=2, unit_price=Decimal("1.50")).save()
    # Separate contexts (sessions): the identity map would otherwise hand back rows `related()` loaded.
    async with context(actor=SYSTEM, org=org):
        got = await load_related(await load_orders(order_ids), "items")
    async with context(actor=SYSTEM, org=org):
        expected = [await o.related("items") for o in await load_orders(order_ids)]
    items = [item for group in got for item in group]
    assert len(items) == parents
    for item in items:
        assert isinstance(item.unit_price, Decimal) and item.unit_price == Decimal("1.50")
        assert isinstance(item.created_at, datetime)
        assert isinstance(item.quantity, int)
    assert [[(i.unit_price, i.created_at) for i in g] for g in got] == [
        [(i.unit_price, i.created_at) for i in g] for g in expected
    ]


async def test_has_many_with_a_large_policy_scope_stays_under_the_parameter_limit(database: Database) -> None:
    # 50 parents x a scope of 700 values would need 35,000 parameters in one statement: more than
    # any supported database takes (SQLite 32766, SQL Server 2100). The chunk shrinks to fit instead.
    org = await make_org("one")
    (c1,) = await make_customers(org, ["Ada"])
    order_ids = await make_orders(org, [c1] * 50)
    for order_id in order_ids:
        await add_items(org, order_id, "A")
    async with context(actor=SYSTEM, org=org):
        item_ids = [item.id for item in await OrderItem.query().get()]
    allowed = item_ids[::2] + list(range(10**6, 10**6 + 700 - len(item_ids[::2])))

    @scope(OrderItem)
    def _allowed(actor: Actor, query: Query[OrderItem]) -> Query[OrderItem]:  # pyright: ignore[reportUnusedFunction]
        return query.where(id__in=allowed)

    viewer = Actor(type="user", id="2", roles=frozenset({"viewer"}))  # scopes apply to users
    async with context(actor=viewer, org=org):
        orders = await load_orders(order_ids)
        with captured_parameters(database.engine) as sent:
            got = await load_related(orders, "items")
    assert [len(g) for g in got] == [1, 0] * 25
    limit = persistence.bind_parameter_limit(database.engine.dialect.name)
    assert sent and max(sent) <= limit


async def test_batch_sizes_follow_the_parameter_budget(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A small budget (as if the database took 60 parameters) makes both kinds of statement split so
    # that keys plus the scope's own values fit.
    monkeypatch.setattr(persistence, "bind_parameter_budget", lambda dialect: 60)
    org = await make_org("one")
    customer_ids = await make_customers(org, [f"C{i}" for i in range(12)])
    order_ids = await make_orders(org, customer_ids)
    for order_id in order_ids:
        await add_items(org, order_id, "A")
    wide = list(range(10**6, 10**6 + 40))  # with the 12 real ids and the org filter: 53 parameters

    @scope(Customer)
    def _customers(actor: Actor, query: Query[Customer]) -> Query[Customer]:  # pyright: ignore[reportUnusedFunction]
        return query.where(id__in=[*customer_ids, *wide])

    @scope(OrderItem)
    def _items(actor: Actor, query: Query[OrderItem]) -> Query[OrderItem]:  # pyright: ignore[reportUnusedFunction]
        return query.where(quantity__in=[1, *range(100, 120)])

    viewer = Actor(type="user", id="2", roles=frozenset({"viewer"}))  # scopes apply to users
    async with context(actor=viewer, org=org):
        orders = await load_orders(order_ids)
        with captured_parameters(database.engine) as customers_sent:
            customers = await load_related(orders, "customer")
        with captured_parameters(database.engine) as items_sent:
            items = await load_related(orders, "items")
    assert [ids_of(c) for c in customers] == customer_ids
    assert [len(g) for g in items] == [1] * 12
    assert max(customers_sent) <= 60 and len(customers_sent) > 1
    assert max(items_sent) <= 60 and len(items_sent) > 1


async def test_a_scope_over_the_budget_still_loads_one_key_per_statement(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A budget smaller than the scope's own parameters leaves no room for keys; the floor of one key
    # (belongs-to) or one parent (has-many) per statement keeps the load working.
    monkeypatch.setattr(persistence, "bind_parameter_budget", lambda dialect: 5)
    org = await make_org("one")
    customer_ids = await make_customers(org, ["A", "B", "C"])
    order_ids = await make_orders(org, customer_ids)
    for order_id, sku in zip(order_ids, "XYZ", strict=True):
        await add_items(org, order_id, sku)

    @scope(Customer)
    def _customers(actor: Actor, query: Query[Customer]) -> Query[Customer]:  # pyright: ignore[reportUnusedFunction]
        return query.where(id__in=[*customer_ids, *range(10**6, 10**6 + 10)])

    @scope(OrderItem)
    def _items(actor: Actor, query: Query[OrderItem]) -> Query[OrderItem]:  # pyright: ignore[reportUnusedFunction]
        return query.where(quantity__in=[1, *range(100, 110)])

    viewer = Actor(type="user", id="2", roles=frozenset({"viewer"}))
    async with context(actor=viewer, org=org):
        orders = await load_orders(order_ids)
        with count_request_queries(database.engine) as customer_counts:
            customers = await load_related(orders, "customer")
        with count_request_queries(database.engine) as item_counts:
            items = await load_related(orders, "items")
    assert [ids_of(c) for c in customers] == customer_ids
    assert [[i.sku for i in g] for g in items] == [["X"], ["Y"], ["Z"]]
    assert customer_counts.statements == 3  # one key each
    assert item_counts.statements == 3  # one parent each


async def test_belongs_to_applies_the_policy_scope_once_per_load(database: Database) -> None:
    # The scoped conditions are built once and reused for counting parameters and for every chunk.
    org = await make_org("one")
    customer_ids = await make_customers(org, ["A", "B"])
    order_ids = await make_orders(org, customer_ids)
    calls: list[str] = []

    @scope(Customer)
    def _counted(actor: Actor, query: Query[Customer]) -> Query[Customer]:  # pyright: ignore[reportUnusedFunction]
        calls.append(actor.id or "")
        return query

    viewer = Actor(type="user", id="2", roles=frozenset({"viewer"}))
    async with context(actor=viewer, org=org):
        orders = await load_orders(order_ids)
        calls.clear()
        got = await load_related(orders, "customer")
    assert [ids_of(c) for c in got] == customer_ids
    assert calls == ["2"]


async def test_has_many_chunk_is_fifty_parents(database: Database) -> None:
    assert persistence.RELATION_BATCH_HAS_MANY_CHUNK == 50
    org = await make_org("one")
    (c1,) = await make_customers(org, ["Ada"])
    order_ids = await make_orders(org, [c1] * 100)
    await add_items(org, order_ids[0], "A")
    await add_items(org, order_ids[-1], "Z")
    async with context(actor=SYSTEM, org=org):
        orders = await load_orders(order_ids)
        with count_request_queries(database.engine) as counts:
            got = await load_related(orders, "items")
    assert [[i.sku for i in g] for g in got] == [["A"]] + [[]] * 98 + [["Z"]]
    assert counts.statements == 2


async def test_has_many_chunks_keys(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(persistence, "RELATION_BATCH_HAS_MANY_CHUNK", 2)
    org = await make_org("one")
    (c1,) = await make_customers(org, ["Ada"])
    order_ids = await make_orders(org, [c1, c1, c1])
    for order_id, sku in zip(order_ids, "ABC", strict=True):
        await add_items(org, order_id, sku)
    async with context(actor=SYSTEM, org=org):
        orders = await load_orders(order_ids)
        with count_request_queries(database.engine) as counts:
            got = await load_related(orders, "items")
        assert [[i.sku for i in g] for g in got] == [["A"], ["B"], ["C"]]
    assert counts.statements == 2


async def test_empty_and_null_keys(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        announcement = Announcement(title="Hi", author=None)
        await announcement.save()
        with count_request_queries(database.engine) as counts:
            assert await load_related([], "customer") == []
            assert await load_related([announcement], "author") == [None]
    assert counts.statements == 0


async def test_unknown_relation_refused(database: Database) -> None:
    org = await make_org("one")
    (c1,) = await make_customers(org, ["Ada"])
    order_ids = await make_orders(org, [c1])
    async with context(actor=SYSTEM, org=org):
        orders = await load_orders(order_ids)
        with pytest.raises(InvalidInput, match="Order has no relation 'nope'") as refused:
            await load_related(orders, "nope")
    assert refused.value.details == {"nope": [{"code": "unknown_relation", "message": "Unknown relation"}]}


async def test_mixed_models_refused(database: Database) -> None:
    org = await make_org("one")
    (c1,) = await make_customers(org, ["Ada"])
    (order_id,) = await make_orders(org, [c1])
    await add_items(org, order_id, "A")
    async with context(actor=SYSTEM, org=org):
        (order,) = await load_orders([order_id])
        (item,) = await OrderItem.query().get()
        with pytest.raises(InvalidInput) as refused:
            await load_related([order, item], "order")
    assert refused.value.details == {"records": [{"code": "mixed_models", "message": "Mixed models"}]}
