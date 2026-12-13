"""The cache rung, cached side: `orders_uncached` with `Meta.cached` on (the one difference between the two apps)."""

from decimal import Decimal
from typing import Literal

from bast import Model
from bast.cache import Cached
from bench.ladder.common import CACHE_TTL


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
        cached = Cached(ttl=CACHE_TTL)
