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

`OrderInvoiceLink` shows the `storage` feature: an order's invoice is a file on the default disk, and the
action hands back a short-lived link to download it:

    OrderInvoiceLink      REST  POST /api/orders/{id}/invoice-link  GraphQL  orderInvoiceLink(orderId)

`CountPendingOrders` is the shop's recurring job: `config/schedule.py` queues it at the top of every hour in
each organization (`panther scheduler`), and a worker runs it as the system actor of that entry.
"""

from datetime import timedelta
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from bast import Action, Context, Job
from bast.errors import NotFound
from bast.storage import disk

from .models import Customer, Order, OrderItem


# --8<-- [start:events-approve-order]
class ApproveOrder(Action):
    """Approve a pending order."""

    policy = "orders.approve"
    tool = True
    tool_description = """Approve a pending order of the caller's organization, by its id: the order's status
    becomes "approved" and the shop is told (the order.approved event). This cannot be undone: there is no
    tool, or any other action, that sets an order back to pending."""

    async def handle(self, ctx: Context, order: Order) -> Order:
        order.status = "approved"
        await order.save()
        ctx.emit("order.approved", order)
        return order
# --8<-- [end:events-approve-order]


class CheckoutItem(BaseModel):
    """One line of a checkout."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sku: Annotated[str, Field(min_length=1, max_length=64)]
    quantity: Annotated[int, Field(gt=0, le=10_000)]
    unit_price: Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]


# --8<-- [start:events-checkout]
class Checkout(Action):
    """Place an order for a customer: the order and its lines are created together, and the
    order's total is computed from the lines."""

    policy = "orders.create"
    path = "/checkout"
    tool = True
    tool_description = """Place a new order for one of the caller's organization's customers, by the customer's
    id, with 1 to 100 lines (sku, quantity, unit price): the order and its lines are created together and the
    total is computed from the lines. This cannot be undone: an order once placed cannot be deleted, so check
    the customer and the lines before calling, and do not call again after a timeout without first checking
    the customer's orders (a second call places a second order)."""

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
# --8<-- [end:events-checkout]


class NewCustomer(BaseModel):
    """One customer to import."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: Annotated[str, Field(min_length=1, max_length=200)]
    email: Annotated[str, Field(min_length=3, max_length=320)]


# --8<-- [start:jobs-import-customers]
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
# --8<-- [end:jobs-import-customers]


class JobQueued(BaseModel):
    """The answer to queueing a job: its id, for `job_status`."""

    job_id: str


# --8<-- [start:jobs-queue-import]
class QueueCustomerImport(Action):
    """Queue an import of customers; the import itself runs in a worker."""

    policy = "customers.import"
    path = "/customers/import"

    async def handle(
        self, ctx: Context, customers: Annotated[list[NewCustomer], Field(min_length=1, max_length=500)]
    ) -> JobQueued:
        job_id = await ImportCustomers.dispatch(customers=customers)
        return JobQueued(job_id=job_id)
# --8<-- [end:jobs-queue-import]


INVOICE_LINK_LIFETIME = timedelta(minutes=5)


class InvoiceLink(BaseModel):
    """A link that downloads an invoice, and how many seconds it works for."""

    url: str
    expires_in: int


# --8<-- [start:storage-invoice-link]
class OrderInvoiceLink(Action):
    """A five-minute download link for an order's invoice, stored on the default disk at
    `invoices/order-<id>.pdf`. The order is loaded in the caller's organization, and `disk()` is that
    organization's view of the disk, so another organization's order or file cannot be reached."""

    policy = "orders.get"
    mutates = False
    audit_reads = True  # handing out access to a file is worth a record

    async def handle(self, ctx: Context, order: Order) -> InvoiceLink:
        path = f"invoices/order-{order.id}.pdf"
        if not await disk().exists(path):
            raise NotFound("This order has no invoice")
        url = await disk().download_link(path, expires_in=INVOICE_LINK_LIFETIME)
        return InvoiceLink(url=url, expires_in=int(INVOICE_LINK_LIFETIME.total_seconds()))
# --8<-- [end:storage-invoice-link]


# --8<-- [start:schedule-count-pending]
class CountPendingOrders(Job):
    """Count the orders still waiting for approval, in the organization the job runs for."""

    policy = "orders.list"
    timeout = 60
    retries = 1

    async def handle(self, ctx: Context) -> None:
        waiting = await Order.where(status="pending").count()
        await ctx.progress(waiting, waiting, f"{waiting} orders waiting for approval")
# --8<-- [end:schedule-count-pending]
