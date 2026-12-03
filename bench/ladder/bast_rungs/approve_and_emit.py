"""Rung 5: approve an order and emit `order.approved` (delivered after the commit and the audit row)."""

from bast import Action, Context

from .shop_models import Order


class ApproveOrder(Action):
    """Approve an order."""

    policy = "orders.approve"

    async def handle(self, ctx: Context, order: Order) -> Order:
        order.status = "approved"
        await order.save()
        ctx.emit("order.approved", order)
        return order
