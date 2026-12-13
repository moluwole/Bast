"""The cache rung, uncached side: the orders of rung 4, with the generated `list` and `get` exposed and no `Meta.cached`."""

from decimal import Decimal
from typing import Literal

from bast import Model


class Customer(Model):
    name: str
    email: str


class Order(Model):
    customer: Customer
    customer_id: int
    organization_id: int  # the generated tenant column, declared for the type checker
    total: Decimal
    status: Literal["pending", "approved", "rejected"] = "pending"

    class Meta:
        expose = ["list", "get"]
