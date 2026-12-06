"""Rung 6: approve an order, emit `order.approved`, and queue `NotifyCustomer` for it (Bast queues a job
dispatched in an action only once the action commits; that is Bast's own contract, tested in Bast's job tests)."""

from bast import Action, Context

from .notify import NotifyCustomer
from .shop_models import Order


class ApproveOrder(Action):
    """Approve an order."""

    policy = "orders.approve"

    async def handle(self, ctx: Context, order: Order) -> Order:
        order.status = "approved"
        await order.save()
        ctx.emit("order.approved", order)
        await NotifyCustomer.dispatch(order_id=order.id)
        return order
