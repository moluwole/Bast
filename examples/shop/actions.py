"""What the shop does beyond plain create/read/update: approving an order, and checking out.

Each action is served by both doors with no extra code:

    ApproveOrder   REST  POST /api/orders/{id}/approve       GraphQL  approveOrder(orderId)
    Checkout       REST  POST /api/checkout                   GraphQL  checkout(customerId, items)

Both run through the one action pipeline: input validation, the record loaded within the caller's
organization (another organization's id is `not_found`), the policy, one transaction, one audit
entry, then the emitted events.
"""

from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from bast import Action, Context

from .models import Customer, Order, OrderItem


class ApproveOrder(Action):
    """Approve a pending order."""

    policy = "orders.approve"

    async def handle(self, ctx: Context, order: Order) -> Order:
        order.status = "approved"
        await order.save()
        ctx.emit("order.approved", order)
        return order


class CheckoutItem(BaseModel):
    """One line of a checkout."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sku: Annotated[str, Field(min_length=1, max_length=64)]
    quantity: Annotated[int, Field(gt=0, le=10_000)]
    unit_price: Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]


class Checkout(Action):
    """Place an order for a customer: the order and its lines are created together, and the
    order's total is computed from the lines."""

    policy = "orders.create"
    path = "/checkout"

    async def handle(
        self, ctx: Context, customer: Customer, items: Annotated[list[CheckoutItem], Field(min_length=1, max_length=100)]
    ) -> Order:
        total = sum((item.unit_price * item.quantity for item in items), Decimal("0"))
        order = Order(customer_id=customer.id, total=total)
        await order.save()
        for item in items:
            line = OrderItem(order_id=order.id, sku=item.sku, quantity=item.quantity, unit_price=item.unit_price)
            await line.save()
        ctx.emit("order.created", order)
        return order
