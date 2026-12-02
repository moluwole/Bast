"""Shared test domain (ruling R7): import these models; never redeclare them."""

from decimal import Decimal
from typing import Literal

from bast import HasMany, Model


class Customer(Model):
    name: str
    email: str


class Order(Model):
    customer: Customer
    total: Decimal
    status: Literal["pending", "approved", "rejected"] = "pending"
    items: HasMany["OrderItem"]


class OrderItem(Model):
    order: Order
    sku: str
    quantity: int
    unit_price: Decimal


class Country(Model):
    name: str
    code: str

    class Meta:
        global_model = True
