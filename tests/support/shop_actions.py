"""Shared test actions over the shop models (ruling R7 applies to actions too: import, never redeclare)."""

from decimal import Decimal

from bast import Action, Context
from tests.support.shop_models import Customer, Order


class ApproveOrder(Action):
    """Approve a pending order."""

    policy = "orders.approve"

    async def handle(self, ctx: Context, order: Order, note: str | None = None) -> Order:
        order.status = "approved"
        await order.save()
        ctx.emit("order.approved", order)
        return order


class CreateOrderNote(Action):
    """Attach a note to an order (checks verb derivation with a resource in the middle)."""

    policy = "orders.approve"
    mutates = False

    async def handle(self, ctx: Context, order: Order, text: str) -> str:
        return text


class Checkout(Action):
    """Create an order for a customer."""

    policy = "orders.create"

    async def handle(self, ctx: Context, customer: Customer, total: Decimal) -> Order:
        order = Order(customer_id=customer.id, total=total)
        await order.save()
        return order


class CountOrders(Action):
    """Count the orders visible in the current organization."""

    policy = "authenticated"
    mutates = False

    async def handle(self, ctx: Context) -> int:
        return await Order.query().count()
