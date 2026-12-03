"""Rungs 2-4: approve an order."""

from bast import Action, Context

from .shop_models import Order


class ApproveOrder(Action):
    """Approve an order."""

    policy = "orders.approve"

    async def handle(self, ctx: Context, order: Order) -> Order:
        order.status = "approved"
        await order.save()
        return order
