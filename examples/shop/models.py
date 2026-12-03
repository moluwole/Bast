"""The shop's data: customers, their orders, and the lines of each order.

Every model here is a tenant model (the default): each row belongs to one organization, and every
query and save is confined to the caller's organization automatically.
"""

from decimal import Decimal
from typing import Literal

from bast import HasMany, Model


class Customer(Model):
    name: str
    email: str

    class Meta:
        expose = ["list", "get", "create"]


class Order(Model):
    customer: Customer
    customer_id: int  # the generated foreign key, declared so the type checker knows it
    organization_id: int  # the generated tenant column, declared for the same reason
    total: Decimal
    status: Literal["pending", "approved", "rejected"] = "pending"
    items: HasMany["OrderItem"]

    class Meta:
        expose = ["list", "get", "create", "update"]


class OrderItem(Model):
    """One line of an order. Not exposed on its own: `Checkout` creates them with their order."""

    order: Order
    order_id: int
    sku: str
    quantity: int
    unit_price: Decimal
