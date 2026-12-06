"""Rung 6: the `NotifyCustomer` job and its policy.

The job takes the order as a record parameter (loaded in the actor's organization, clerk scope
applied), so it runs as the manager who approved, and its work is the shared
`common.customer_notified`. The default `mutates = True` is what makes Bast audit every attempt of
a job (a `mutates = False` action is audited only when it is denied or fails), so it is left as it
is: the audit row (`notify_customer`, via "job") is part of the work the Celery twin must repeat.
"""

from bast import Actor, Context, Job, policy
from bench.ladder.common import MANAGER_ROLE, customer_notified

from .shop_models import Order


@policy("orders.notify")
def can_notify(actor: Actor, order: Order | None) -> bool:
    return actor.has_role(MANAGER_ROLE) and order is not None


class NotifyCustomer(Job):
    """Tell the customer their order was approved."""

    policy = "orders.notify"

    async def handle(self, ctx: Context, order: Order) -> None:
        await customer_notified(order.id)
