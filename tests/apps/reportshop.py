"""A small Bast app for the report door tests: reports over the shared shop models, and their policies.

Like `tests.apps.minishop`, it declares no models of its own, so a test can evict it from
`sys.modules` and build a fresh app inside its registry snapshot: importing it again registers its
policies and reports again. `create_app(features=...)` builds it with other features (without
`reports`, to see that its reports are not served).
"""

from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

from bast import Context, policy
from bast._context import Actor
from bast.app import Bast
from bast.models.aggregate import Aggregate
from bast.models.query import Query
from bast.reports import Column, Count, Month, Report, Series, Sum
from bast.settings import Settings
from tests.conftest import ALL_FEATURES
from tests.support.shop_models import Country, Customer, Order

__all__ = [
    "FEATURES",
    "CachedCustomerOrders",
    "CachedEcho",
    "CachedMaybeCustomer",
    "CachedOrderCount",
    "Countries",
    "CustomerOrders",
    "OrdersByMonthAndStatus",
    "OrdersByStatus",
    "RevenueByMonth",
    "create_app",
]

FEATURES = (*ALL_FEATURES, "reports")

MANAGERS = frozenset({"owner", "admin"})


def _member(actor: Actor, record: Any | None) -> bool:
    """Anyone acting in an organization (a membership or an API key gives a role)."""
    return bool(actor.roles)


def _manager(actor: Actor, record: Any | None) -> bool:
    return bool(actor.roles & MANAGERS)


# The shared shop models expose CRUD actions, and the shared shop actions (`tests.support.shop_actions`,
# registered once another test module imports them) are served too: every served action needs its policy.
# The report tests never call them, so reads go to any member and every write to a manager only.
for _op in ("list", "get"):
    policy(f"customers.{_op}")(_member)
for _op in ("create", "update", "delete"):
    policy(f"customers.{_op}")(_manager)
policy("orders.list")(_member)
policy("orders.get")(_member)
policy("orders.create")(_manager)
policy("orders.approve")(_manager)
policy("reports.orders")(_member)
policy("reports.revenue")(_manager)

CACHED_OPEN = {"open": True}
"""The cached report's policy also asks this switch, so a test can refuse a caller whose cache key is unchanged."""


@policy("reports.cached")
def _manager_while_open(actor: Actor, record: Any | None) -> bool:
    return _manager(actor, record) and CACHED_OPEN["open"]


class OrdersByStatus(Report):
    """How many orders there are in each status, and their total."""

    policy = "reports.orders"
    columns = (
        Column("status"),
        Column("orders", type="integer"),
        Column("revenue", type="decimal"),
    )

    async def query(self, ctx: Context, min_total: Decimal = Decimal("0")) -> Aggregate[Order]:
        return (
            Order.where(total__gte=min_total)
            .aggregate(status="status", orders=Count(), revenue=Sum("total"))
            .order_by("status")
        )


class RevenueByMonth(Report):
    """Revenue per month, from `start` up to (not including) `end`."""

    policy = "reports.revenue"
    columns = (Column("month", type="date"), Column("revenue", type="decimal"))
    series = Series(x="month")

    async def query(self, ctx: Context, start: date, end: date) -> Aggregate[Order]:
        # created_at is a datetime: the days start at midnight UTC, as the month buckets do.
        since, until = (datetime.combine(day, time(), UTC) for day in (start, end))
        return (
            Order.where(created_at__gte=since, created_at__lt=until)
            .aggregate(month=Month("created_at"), revenue=Sum("total"))
            .order_by("month")
        )


class CustomerOrders(Report):
    """One customer's orders (a record parameter: loaded in the caller's organization)."""

    policy = "reports.orders"
    columns = (Column("id", type="integer"), Column("total", type="decimal"), Column("status"))

    async def query(self, ctx: Context, customer: Customer) -> Query[Order]:
        return Order.where(customer_id=customer.id).order_by("id")


class OrdersByMonthAndStatus(Report):
    """Orders per month, one series per status (a split series read from the database)."""

    policy = "reports.orders"
    columns = (Column("month", type="date"), Column("status"), Column("orders", type="integer"))
    series = Series(x="month", split_by="status")

    async def query(self, ctx: Context) -> Aggregate[Order]:
        return Order.query().aggregate(month=Month("created_at"), status="status", orders=Count()).order_by(
            "month", "status"
        )


class Countries(Report):
    """Every country (a global model: the same rows in every organization)."""

    policy = "reports.orders"
    columns = (Column("code"), Column("name"))

    async def query(self, ctx: Context) -> Query[Country]:
        return Country.query().order_by("code")


class CachedOrderCount(Report):
    """How many orders there are, reused for a minute (only managers, while `CACHED_OPEN` says so)."""

    policy = "reports.cached"
    columns = (Column("orders", type="integer"),)
    cache_ttl = 60

    async def query(self, ctx: Context, status: str | None = None) -> Aggregate[Order]:
        orders = Order.query() if status is None else Order.where(status=status)
        return orders.aggregate(orders=Count())


class CachedCustomerOrders(CustomerOrders):
    """`CustomerOrders`, reused for a minute: keyed by the customer's id."""

    cache_ttl = 60


class CachedMaybeCustomer(Report):
    """Orders of one customer, or of all when none is given (an optional record parameter), reused for a minute."""

    policy = "reports.orders"
    columns = (Column("orders", type="integer"),)
    cache_ttl = 60

    async def query(self, ctx: Context, customer: Customer | None = None) -> Aggregate[Order]:
        orders = Order.query() if customer is None else Order.where(customer_id=customer.id)
        return orders.aggregate(orders=Count())


class CachedEcho(Report):
    """Its parameters, as given, reused for a minute: values a cache key must tell apart."""

    policy = "reports.orders"
    columns = (Column("echo"),)
    cache_ttl = 60

    async def query(self, ctx: Context, n: int = 0, x: float | None = None, tag: str = "") -> list[dict[str, Any]]:
        return [{"echo": f"{n} {x} {tag!r}"}]


def create_app(settings: Settings | None = None, features: Sequence[str] = FEATURES) -> Bast:
    return Bast(modules=[__name__], features=tuple(features), settings=settings)
