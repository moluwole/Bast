"""`Query.aggregate()`: groups, measures, date buckets, scoping and refusals."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text, update

from bast import Model
from bast._context import Actor, context, current_context, system
from bast.auth import User
from bast.database import Database
from bast.database.dialect import dialect_name
from bast.errors import ConfigurationError, InvalidInput, MissingContextError
from bast.models.aggregate import Avg, Count, Day, Max, Min, Month, Sum, Year
from bast.models.query import Query
from bast.models import registry
from bast.organizations import Organization
from bast.policies import scope
from tests.conftest import ALL_FEATURES
from tests.support.shop_models import Customer, Order

SYSTEM = system("test")


async def make_org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=slug.title(), slug=slug)
        await org.save()
        return org.id


async def make_orders(
    org_id: int, totals: list[str], status: str = "pending", created: list[datetime] | None = None
) -> list[int]:
    async with context(actor=SYSTEM, org=org_id):
        customer = Customer(name="Ada", email="ada@example.com")
        await customer.save()
        ids: list[int] = []
        for position, total in enumerate(totals):
            order = Order(customer_id=customer.id, total=Decimal(total), status=status)  # pyright: ignore[reportArgumentType]
            await order.save()
            ids.append(order.id)
            if created is not None:
                await current_context().session.execute(
                    update(Order.__table__).where(Order.__table__.c.id == order.id).values(created_at=created[position])
                )
        return ids


def same(rows: list[dict[str, Any]], expected: list[dict[str, Any]]) -> None:
    """Rows equal, comparing numbers through `Decimal(str(x))` so the database's scale does not matter."""

    def norm(row: dict[str, Any]) -> dict[str, Any]:
        return {
            k: Decimal(str(v)) if isinstance(v, int | float | Decimal) and not isinstance(v, bool) else v
            for k, v in row.items()
        }

    assert [norm(r) for r in rows] == [norm(r) for r in expected]


async def test_count_and_sum_grouped_by_status(database: Database) -> None:
    org = await make_org("acme")
    await make_orders(org, ["10", "20"])
    await make_orders(org, ["5"], status="approved")
    async with context(actor=SYSTEM, org=org):
        rows = await Order.query().aggregate(status="status", n=Count(), total=Sum("total")).get()
    assert [list(r) for r in rows] == [["status", "n", "total"]] * 2
    same(
        rows,
        [
            {"status": "approved", "n": 1, "total": Decimal("5")},
            {"status": "pending", "n": 2, "total": Decimal("30")},
        ],
    )


async def test_avg_min_max(database: Database) -> None:
    org = await make_org("acme")
    await make_orders(org, ["10", "20", "30"])
    async with context(actor=SYSTEM, org=org):
        (row,) = await Order.query().aggregate(avg=Avg("total"), lo=Min("total"), hi=Max("total")).get()
    assert list(row) == ["avg", "lo", "hi"]
    assert abs(Decimal(str(row["avg"])) - Decimal("20")) < Decimal("0.001")
    assert Decimal(str(row["lo"])) == 10
    assert Decimal(str(row["hi"])) == 30


async def test_count_of_a_field_skips_nulls(database: Database) -> None:
    org = await make_org("acme")
    async with context(actor=SYSTEM, org=org):
        await Customer(name="A", email="a@x.io", nickname="a").save()
        await Customer(name="B", email="b@x.io").save()
        rows = await Customer.query().aggregate(rows=Count(), named=Count("nickname")).get()
    assert rows == [{"rows": 2, "named": 1}]


async def test_scoped_to_the_context_organization(database: Database) -> None:
    org1, org2 = await make_org("one"), await make_org("two")
    await make_orders(org1, ["1", "2"])
    await make_orders(org2, ["3"])
    async with context(actor=SYSTEM, org=org1):
        assert await Order.query().aggregate(n=Count()).get() == [{"n": 2}]
    async with context(actor=SYSTEM, org=None):
        assert await Order.query().aggregate(n=Count()).get() == [{"n": 0}]


async def test_policy_scope_narrows_the_aggregate(database: Database) -> None:
    org = await make_org("acme")
    await make_orders(org, ["1", "2"])
    await make_orders(org, ["3"], status="approved")

    @scope(Order)
    def approved_only(actor: Actor, query: Query[Order]) -> Query[Order]:
        return query.where(status="approved") if actor.has_role("clerk") else query

    clerk = Actor(type="user", id="2", roles=frozenset({"clerk"}))
    async with context(actor=clerk, org=org):
        assert await Order.query().aggregate(n=Count()).get() == [{"n": 1}]
    async with context(actor=SYSTEM, org=org):
        assert await Order.query().aggregate(n=Count()).get() == [{"n": 3}]


JAN_END = datetime(2026, 1, 31, 23, 30, tzinfo=UTC)
FEB_START = datetime(2026, 2, 1, 0, 10, tzinfo=UTC)
FEB_MID = datetime(2026, 2, 15, 12, 0, tzinfo=UTC)


async def dated(database: Database) -> int:
    org = await make_org("acme")
    await make_orders(org, ["1", "2", "3"], created=[JAN_END, FEB_START, FEB_MID])
    return org


async def test_month_bucket_is_first_day_utc(database: Database) -> None:
    org = await dated(database)
    async with context(actor=SYSTEM, org=org):
        rows = await Order.query().aggregate(month=Month("created_at"), n=Count()).get()
    assert rows == [{"month": date(2026, 1, 1), "n": 1}, {"month": date(2026, 2, 1), "n": 2}]


async def test_day_bucket(database: Database) -> None:
    org = await dated(database)
    async with context(actor=SYSTEM, org=org):
        rows = await Order.query().aggregate(day=Day("created_at"), n=Count()).get()
    assert rows == [
        {"day": date(2026, 1, 31), "n": 1},
        {"day": date(2026, 2, 1), "n": 1},
        {"day": date(2026, 2, 15), "n": 1},
    ]


async def test_year_bucket(database: Database) -> None:
    org = await dated(database)
    async with context(actor=SYSTEM, org=org):
        rows = await Order.query().aggregate(year=Year("created_at"), n=Count()).get()
    assert rows == [{"year": date(2026, 1, 1), "n": 3}]


async def test_order_by_measure_and_limit(database: Database) -> None:
    org = await make_org("acme")
    await make_orders(org, ["10", "20"])
    await make_orders(org, ["5"], status="approved")
    await make_orders(org, ["100"], status="rejected")
    async with context(actor=SYSTEM, org=org):
        rows = await Order.query().aggregate(status="status", total=Sum("total")).order_by("-total").limit(1).get()
    same(rows, [{"status": "rejected", "total": Decimal("100")}])


async def test_unknown_field_is_invalid_input(database: Database) -> None:
    with pytest.raises(InvalidInput):
        Order.query().aggregate(x="nope", n=Count())
    with pytest.raises(InvalidInput):
        Order.query().aggregate(x=Sum("nope"))
    with pytest.raises(InvalidInput):
        Order.query().aggregate(x=Month("nope"), n=Count())


async def test_unknown_order_name_is_invalid_input(database: Database) -> None:
    with pytest.raises(InvalidInput) as refused:
        Order.query().aggregate(n=Count()).order_by("-total")
    assert refused.value.details == {"total": [{"code": "not_an_aggregate_output", "message": "Not an output of this aggregate"}]}


async def test_only_a_date_field_is_bucketed(database: Database) -> None:
    with pytest.raises(InvalidInput) as refused:
        Order.query().aggregate(x=Month("status"), n=Count())
    assert refused.value.details == {"status": [{"code": "not_a_date_field", "message": "Not a date or datetime field"}]}


async def test_hidden_field_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="hidden"):
        User.query().aggregate(h="password_hash", n=Count())
    with pytest.raises(ConfigurationError, match="hidden"):
        User.query().aggregate(m=Max("password_hash"))
    with pytest.raises(ConfigurationError, match="hidden"):
        User.query().aggregate(c=Count("password_hash"))


async def test_needs_a_measure() -> None:
    with pytest.raises(ConfigurationError, match="Count"):
        Order.query().aggregate(status="status")
    with pytest.raises(ConfigurationError):
        Order.query().aggregate()


async def test_query_order_by_or_limit_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="aggregate"):
        Order.query().order_by("total").aggregate(n=Count())
    with pytest.raises(ConfigurationError, match="aggregate"):
        Order.query().limit(3).aggregate(n=Count())


async def test_needs_a_context(database: Database) -> None:
    with pytest.raises(MissingContextError):
        await Order.query().aggregate(n=Count()).get()


async def test_null_group_key_sorts_last(database: Database) -> None:
    org = await make_org("acme")
    async with context(actor=SYSTEM, org=org):
        for name, nickname in [("A", "zed"), ("B", None), ("C", "amy"), ("D", None)]:
            await Customer(name=name, email=f"{name}@x.io", nickname=nickname).save()
        rows = await Customer.query().aggregate(nick="nickname", n=Count()).get()
        desc = await Customer.query().aggregate(nick="nickname", n=Count()).order_by("-nick").get()
    assert rows == [{"nick": "amy", "n": 1}, {"nick": "zed", "n": 1}, {"nick": None, "n": 2}]
    assert [r["nick"] for r in desc] == ["zed", "amy", None]


async def test_empty_table(database: Database) -> None:
    org = await make_org("acme")
    async with context(actor=SYSTEM, org=org):
        assert await Order.query().aggregate(status="status", n=Count()).get() == []
        assert await Order.query().aggregate(n=Count()).get() == [{"n": 0}]


async def test_buckets_ignore_the_session_time_zone(database: Database) -> None:
    """A date field is a calendar day and a datetime is read in UTC, whatever zone the session is in."""
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Booking(Model):
            day: date
            at: datetime

            class Meta:
                global_model = True

        registry.configure(features=frozenset(ALL_FEATURES))
        table = registry.metadata.tables[Booking.__bast__.table_name]
        async with database.engine.begin() as conn:
            await conn.run_sync(table.create)
        try:
            async with context(actor=SYSTEM, org=None):
                await Booking(day=date(2026, 3, 1), at=datetime(2026, 3, 1, 1, 0, tzinfo=UTC)).save()
                await Booking(day=date(2026, 3, 31), at=datetime(2026, 3, 31, 23, 0, tzinfo=UTC)).save()
            for zone in ("Asia/Tokyo", "America/Los_Angeles"):
                async with context(actor=SYSTEM, org=None) as ctx:
                    if dialect_name(ctx.session) == "postgresql":
                        await ctx.session.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
                    by_day = await Booking.query().aggregate(d=Day("day"), n=Count()).get()
                    by_at = await Booking.query().aggregate(m=Month("at"), n=Count()).get()
                    by_month = await Booking.query().aggregate(m=Month("day"), n=Count()).get()
                assert by_day == [{"d": date(2026, 3, 1), "n": 1}, {"d": date(2026, 3, 31), "n": 1}]
                assert by_at == [{"m": date(2026, 3, 1), "n": 2}]
                assert by_month == [{"m": date(2026, 3, 1), "n": 2}]
        finally:
            async with database.engine.begin() as conn:
                await conn.run_sync(table.drop)


async def test_a_bad_limit_names_the_problem_not_the_number() -> None:
    with pytest.raises(InvalidInput) as raised:
        Order.query().aggregate(n=Count()).limit(-1)
    assert raised.value.details == {"limit": [{"code": "must_be_non_negative", "message": "Must be a non-negative integer"}]}
