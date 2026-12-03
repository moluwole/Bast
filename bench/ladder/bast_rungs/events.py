"""Rung 5: the `order.approved` handler."""

from bast import on
from bench.ladder.common import order_approved

from .shop_models import Order


@on("order.approved")
async def count_approved(order: Order) -> None:
    await order_approved(order.id)
