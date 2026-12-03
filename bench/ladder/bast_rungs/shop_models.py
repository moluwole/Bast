"""Rungs 2-5: the orders (a customer's order is a row; the tenant column exists only with organizations)."""

from decimal import Decimal
from typing import Literal

from bast import Model


class Customer(Model):
    name: str
    email: str


class Order(Model):
    customer: Customer
    customer_id: int
    organization_id: int  # the generated tenant column (rung 4 and up), declared for the type checker
    total: Decimal
    status: Literal["pending", "approved", "rejected"] = "pending"

    class Meta:
        expose = ["list"]
