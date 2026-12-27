"""Named policies and per-actor list scopes."""

from decimal import Decimal

import pytest

from bast import policies
from bast._context import ANONYMOUS, Actor, context, system
from bast.database import Database
from bast.errors import ConfigurationError, PolicyDenied
from bast.models.query import Query
from bast.policies import apply_scopes, check, ensure_registered, policy, scope
from bast.organizations import Organization
from tests.support.shop_models import Customer, Order

MANAGER = Actor(type="user", id="1", roles=frozenset({"manager"}))
CLERK = Actor(type="user", id="2", roles=frozenset({"clerk"}))


async def test_check_allows_and_denies() -> None:
    @policy("orders.approve")
    def can_approve(actor: Actor, record: object | None) -> bool:
        return actor.has_role("manager")

    await check("orders.approve", MANAGER)
    with pytest.raises(PolicyDenied):
        await check("orders.approve", CLERK)


async def test_async_policy_is_awaited() -> None:
    @policy("slow")
    async def slow(actor: Actor, record: object | None) -> bool:
        return actor.has_role("manager")

    await check("slow", MANAGER)
    with pytest.raises(PolicyDenied):
        await check("slow", CLERK)


async def test_record_aware_policy() -> None:
    @policy("orders.own")
    def owner_only(actor: Actor, record: object | None) -> bool:
        return isinstance(record, Order) and str(record.customer_id) == actor.id

    mine = Order(customer_id=1, total=Decimal("1"))
    await check("orders.own", MANAGER, mine)
    with pytest.raises(PolicyDenied):
        await check("orders.own", CLERK, mine)


async def test_builtin_policies() -> None:
    await check("public", ANONYMOUS)
    await check("authenticated", CLERK)
    with pytest.raises(PolicyDenied):
        await check("authenticated", ANONYMOUS)


async def test_unknown_policy_raises_configuration_error() -> None:
    with pytest.raises(ConfigurationError):
        await check("nope", MANAGER)


def test_duplicate_policy_name_raises() -> None:
    @policy("dup")
    def first(actor: Actor, record: object | None) -> bool:
        return True

    with pytest.raises(ConfigurationError):

        @policy("dup")
        def second(actor: Actor, record: object | None) -> bool:
            return True

    with pytest.raises(ConfigurationError):

        @policy("public")
        def third(actor: Actor, record: object | None) -> bool:
            return True


def test_registry_snapshot_restores_and_keeps_builtins() -> None:
    with policies._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        @policy("temp")
        def temp(actor: Actor, record: object | None) -> bool:
            return True

        ensure_registered(["temp"])
    with pytest.raises(ConfigurationError):
        ensure_registered(["temp"])
    ensure_registered(["public", "authenticated"])


def test_ensure_registered_lists_all_missing() -> None:
    with pytest.raises(ConfigurationError) as info:
        ensure_registered(["public", "a.missing", "b.missing"])
    assert "a.missing" in str(info.value)
    assert "b.missing" in str(info.value)
    assert "public" not in str(info.value)


async def _two_customers_with_orders(org_id: int) -> tuple[int, int]:
    async with context(actor=system("test"), org=org_id):
        ids: list[int] = []
        for name in ("Ada", "Bob"):
            customer = Customer(name=name, email=f"{name}@example.com")
            await customer.save()
            await Order(customer_id=customer.id, total=Decimal("5")).save()
            ids.append(customer.id)
        return ids[0], ids[1]


async def _org(slug: str) -> int:
    async with context(actor=system("test"), org=None):
        org = Organization(name=slug, slug=slug)
        await org.save()
        return org.id


async def test_scope_filters_list(database: Database) -> None:
    org = await _org("acme")
    ada, bob = await _two_customers_with_orders(org)

    @scope(Order)
    def own_orders(actor: Actor, query: Query[Order]) -> Query[Order]:
        if actor.has_role("customer"):
            return query.where(customer_id=int(actor.id or 0))
        return query

    shopper = Actor(type="user", id=str(ada), roles=frozenset({"customer"}))
    async with context(actor=shopper, org=org):
        assert await Order.query().count() == 1
        assert [o.customer_id for o in await Order.query().get()] == [ada]
    async with context(actor=MANAGER, org=org):
        assert await Order.query().count() == 2
    assert bob != ada


async def test_scopes_compose(database: Database) -> None:
    org = await _org("acme")
    ada, _ = await _two_customers_with_orders(org)

    @scope(Order)
    def only_ada(actor: Actor, query: Query[Order]) -> Query[Order]:
        return query.where(customer_id=ada)

    @scope(Order)
    def only_big(actor: Actor, query: Query[Order]) -> Query[Order]:
        return query.where(total__gte=Decimal("100"))

    async with context(actor=MANAGER, org=org):
        assert await Order.query().count() == 0


async def test_system_actor_bypasses_scopes_but_not_org(database: Database) -> None:
    org_a = await _org("a")
    org_b = await _org("b")
    await _two_customers_with_orders(org_a)

    @scope(Order)
    def nothing(actor: Actor, query: Query[Order]) -> Query[Order]:
        return query.where(customer_id=-1)

    async with context(actor=system("test"), org=org_a):
        assert await Order.query().count() == 2
    async with context(actor=system("test"), org=org_b):
        assert await Order.query().count() == 0


async def test_scope_returning_non_query_is_configuration_error(database: Database) -> None:
    org = await _org("acme")

    @scope(Order)
    def broken(actor: Actor, query: Query[Order]) -> Query[Order]:
        return None  # pyright: ignore[reportReturnType]

    async with context(actor=MANAGER, org=org):
        with pytest.raises(ConfigurationError):
            await Order.query().count()


def test_apply_scopes_without_scopes_is_identity() -> None:
    query = Order.query()
    assert apply_scopes(Order, MANAGER, query) is query


async def test_scope_cannot_drop_earlier_conditions(database: Database) -> None:
    org = await _org("acme")
    ada, _ = await _two_customers_with_orders(org)

    @scope(Order)
    def fresh(actor: Actor, query: Query[Order]) -> Query[Order]:
        return Order.query()

    async with context(actor=MANAGER, org=org):
        with pytest.raises(ConfigurationError):
            await Order.where(customer_id=ada).count()


async def test_non_bool_policy_result_is_configuration_error() -> None:
    @policy("stringy")
    def stringy(actor: Actor, record: object | None) -> bool:
        return "yes"  # pyright: ignore[reportReturnType]

    @policy("listy")
    async def listy(actor: Actor, record: object | None) -> bool:
        return [1]  # pyright: ignore[reportReturnType]

    for name in ("stringy", "listy"):
        with pytest.raises(ConfigurationError):
            await check(name, MANAGER)


async def test_policy_exception_propagates() -> None:
    @policy("boom")
    def boom(actor: Actor, record: object | None) -> bool:
        raise RuntimeError("bug")

    with pytest.raises(RuntimeError):
        await check("boom", MANAGER)


async def test_scope_applies_to_find_and_paginate(database: Database) -> None:
    org = await _org("acme")
    ada, bob = await _two_customers_with_orders(org)

    @scope(Order)
    def own_orders(actor: Actor, query: Query[Order]) -> Query[Order]:
        return query.where(customer_id=ada)

    async with context(actor=system("test"), org=org):
        bobs = (await Order.where(customer_id=bob).get())[0]
    async with context(actor=MANAGER, org=org):
        assert await Order.find(bobs.id) is None
        page = await Order.query().paginate(first=10)
        assert [o.customer_id for o in page.items] == [ada]


async def test_default_policy_denies_until_the_app_registers_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.policies import register_default

    # Copies: a default survives `_registry_snapshot`, so this one would stay for every later test.
    for registry in ("_DEFAULTS", "_policies"):
        monkeypatch.setattr(policies, registry, dict(getattr(policies, registry)))

    def nobody(actor: Actor, record: object | None) -> bool:
        return False

    register_default("test.defaulted", nobody)
    ensure_registered(["test.defaulted"])  # a default counts as registered: startup does not refuse it
    with pytest.raises(PolicyDenied):
        await check("test.defaulted", MANAGER)
    with policies._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        @policy("test.defaulted")
        def managers(actor: Actor, record: object | None) -> bool:
            return actor.has_role("manager")

        await check("test.defaulted", MANAGER)
        with pytest.raises(ConfigurationError, match="already registered"):

            @policy("test.defaulted")
            def again(actor: Actor, record: object | None) -> bool:
                return True

    with pytest.raises(PolicyDenied):  # the app's policy went with its snapshot; the default is back
        await check("test.defaulted", MANAGER)
    register_default("test.defaulted", nobody)  # the same default again is fine
    with pytest.raises(ConfigurationError, match="already registered"):
        register_default("test.defaulted", managers)
