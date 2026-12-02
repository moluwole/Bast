"""Shared test domain (ruling R7): import these models; never redeclare them."""

from decimal import Decimal
from typing import Literal

from bast import HasMany, Model


class Customer(Model):
    name: str
    email: str
    organization_id: int  # optional typing-only declaration of the generated tenant column


class Order(Model):
    customer: Customer
    customer_id: int  # optional: makes the generated FK column visible to the type checker
    total: Decimal
    status: Literal["pending", "approved", "rejected"] = "pending"
    items: HasMany["OrderItem"]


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


# Typed usage, checked by the repo-wide pyright run (tests/support is in its include list).
def customer_id_of(order: Order) -> int:
    return order.customer_id


def order_id_of(item: OrderItem) -> int:
    return item.order_id


def organization_id_of(customer: Customer) -> int:
    return customer.organization_id
