"""What the shop does beyond plain create/read/update: approving an order, and checking out.

Each action is served by both doors with no extra code:

    ApproveOrder   REST  POST /api/orders/{id}/approve       GraphQL  approveOrder(orderId)
    Checkout       REST  POST /api/checkout                   GraphQL  checkout(customerId, items)

Both run through the one action pipeline: input validation, the record loaded within the caller's
organization (another organization's id is `not_found`), the policy, one transaction, one audit
entry, then the emitted events.

Importing customers shows the `jobs` feature. `QueueCustomerImport` is an ordinary action that
checks the input, queues an `ImportCustomers` job and answers at once with the job's id; a worker
(`panther worker`) runs the job later, as the person who queued it, and reports its progress:

    QueueCustomerImport   REST  POST /api/customers/import   GraphQL  queueCustomerImport(customers)
    job_status            REST  POST /api/jobs/status        GraphQL  jobStatus(jobId)

`CountPendingOrders` is the shop's recurring job: `config/schedule.py` queues it every minute in
each organization (`panther scheduler`), and a worker runs it as the system actor of that entry.
"""

from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from bast import Action, Context, Job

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


class NewCustomer(BaseModel):
    """One customer to import."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: Annotated[str, Field(min_length=1, max_length=200)]
    email: Annotated[str, Field(min_length=3, max_length=320)]


class ImportCustomers(Job):
    """Create customers from a list, reporting progress as it goes."""

    policy = "customers.import"
    timeout = 600  # seconds a run may take before it is cancelled and counted as failed
    retries = 2  # tried again twice after a failure, waiting 5 and then 10 seconds

    async def handle(
        self, ctx: Context, customers: Annotated[list[NewCustomer], Field(min_length=1, max_length=500)]
    ) -> None:
        await ctx.progress(0, len(customers), "starting")
        for done, new in enumerate(customers, start=1):
            await Customer(name=new.name, email=new.email).save()
            await ctx.progress(done, len(customers), f"imported {new.name}")


class JobQueued(BaseModel):
    """The answer to queueing a job: its id, for `job_status`."""

    job_id: str


class QueueCustomerImport(Action):
    """Queue an import of customers; the import itself runs in a worker."""

    policy = "customers.import"
    path = "/customers/import"

    async def handle(
        self, ctx: Context, customers: Annotated[list[NewCustomer], Field(min_length=1, max_length=500)]
    ) -> JobQueued:
        job_id = await ImportCustomers.dispatch(customers=customers)
        return JobQueued(job_id=job_id)


class CountPendingOrders(Job):
    """Count the orders still waiting for approval, in the organization the job runs for."""

    policy = "orders.list"
    timeout = 60
    retries = 1

    async def handle(self, ctx: Context) -> None:
        waiting = await Order.where(status="pending").count()
        await ctx.progress(waiting, waiting, f"{waiting} orders waiting for approval")
