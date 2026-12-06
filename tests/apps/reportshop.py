"""A small Bast app for the report door tests: three reports over the shared shop models, and their policies.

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
from tests.support.shop_models import Customer, Order

__all__ = ["FEATURES", "CustomerOrders", "OrdersByStatus", "RevenueByMonth", "create_app"]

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


def create_app(settings: Settings | None = None, features: Sequence[str] = FEATURES) -> Bast:
    return Bast(modules=[__name__], features=tuple(features), settings=settings)
