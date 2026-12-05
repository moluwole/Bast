"""Shared test domain (ruling R7): import these models; never redeclare them."""

from decimal import Decimal
from typing import Literal, assert_type

from bast import HasMany, Model, field
from bast.models.query import Page, Query


class Customer(Model):
    name: str = field(max_length=200)  # bounded: generated create/update must enforce it
    email: str
    nickname: str | None = None
    organization_id: int  # optional typing-only declaration of the generated tenant column

    class Meta:
        expose = ["list", "get", "create", "update", "delete"]


class Order(Model):
    customer: Customer
    customer_id: int  # optional: makes the generated FK column visible to the type checker
    total: Decimal
    status: Literal["pending", "approved", "rejected"] = "pending"
    items: HasMany["OrderItem"]

    class Meta:
        expose = ["list", "get"]


class OrderItem(Model):
    order_id: int  # may also come before its belongs-to
    order: Order
    sku: str
    quantity: int
    unit_price: Decimal


class Country(Model):
    name: str
    code: str

    class Meta:
        global_model = True


class Announcement(Model):
    """A global model holding a reference to a tenant model (ruling R10)."""

    title: str
    author: Customer | None

    class Meta:
        global_model = True


# Typed usage, checked by the repo-wide pyright run (tests/support is in its include list).
def customer_id_of(order: Order) -> int:
    return order.customer_id


def order_id_of(item: OrderItem) -> int:
    return item.order_id


def organization_id_of(customer: Customer) -> int:
    return customer.organization_id


async def typed_queries() -> None:
    """The query API keeps the model type (checked by pyright, never run)."""
    query = Order.where(total__gte=Decimal("1")).order_by("-total").limit(5)
    assert_type(query, Query[Order])
    assert_type(await query.get(), list[Order])
    assert_type(await query.first(), Order | None)
    assert_type(await query.paginate(first=10), Page[Order])
    assert_type(await Order.find(1), Order | None)
    assert_type(await Order.find_or_fail(1), Order)
    assert_type(await Customer.query().count(), int)
