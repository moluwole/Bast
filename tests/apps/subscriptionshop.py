"""The app for tests/subscriptions/test_delivery.py: built with `database`, `auth`, `organizations`, `audit` and
`realtime`, so subscribers are real users in real organizations.

- `Order`, an organization's row with an owner, a belongs-to `customer` and has-many `lines`, opted into every
  change (`Meta.subscriptions = True`). As in `realtimeshop`: `orders.get` lets the owner, or a member with the
  organization role "owner", read it; `orders.list` any signed-in caller, narrowed by a list scope to the
  caller's own orders unless they hold "owner". `Customer` and `Line` are readable by any signed-in caller.
- `place_order` saves an order owned by the caller (with a customer and lines), `rename_order` renames one,
  `reassign_order` (role "owner") gives it to another owner, `cancel_order` (role "owner") deletes it, and
  `approve_order` emits `order.approved` (an `Order` subscription, which also has a queued handler);
  `raise_alert` emits the JSON subscription `alerts.raised`, whose policy `alerts.read` needs the role "owner".

It declares its models itself, so it is built with the `fresh_process` fixture.
"""

from typing import Any

from bast import Action, Context, HasMany, Model, field, on, policy
from bast._context import Actor
from bast.models.query import Query
from bast.policies import scope
from bast.subscriptions import subscription


class Customer(Model):
    name: str = field(max_length=80)

    class Meta:
        expose = ["get", "list"]


class Order(Model):
    item: str = field(max_length=80)
    owner_id: int
    customer: Customer
    customer_id: int
    lines: HasMany["Line"]

    class Meta:
        expose = ["get", "list"]
        subscriptions = True


class Line(Model):
    order: Order
    order_id: int
    sku: str = field(max_length=20)

    class Meta:
        expose = ["get", "list"]


def _is_owner_role(actor: Actor) -> bool:
    return "owner" in actor.roles


@policy("orders.get")
def _can_read(actor: Actor, record: Any | None) -> bool:
    return record is not None and (actor.id == str(record.owner_id) or _is_owner_role(actor))


@policy("orders.list")
@policy("customers.get")
@policy("customers.list")
@policy("lines.get")
@policy("lines.list")
def _signed_in(actor: Actor, record: Any | None) -> bool:
    return actor.type != "anonymous"


@scope(Order)
def _own_orders(actor: Actor, query: Query[Order]) -> Query[Order]:
    if _is_owner_role(actor) or actor.id is None:
        return query
    return query.where(owner_id=int(actor.id)) if actor.id.isdigit() else query.where(owner_id=-1)


@policy("shop.admin")
@policy("alerts.read")
def _owner_role(actor: Actor, record: Any | None) -> bool:
    return _is_owner_role(actor)


subscription("order.approved", model=Order)
subscription("alerts.raised", policy="alerts.read")


@on("order.approved", queued=True)
async def _approved(ctx: Any, payload: Any) -> None:
    return None


class PlaceOrder(Action):
    """Save an order owned by the calling user, for a new customer `customer`, with one line per sku."""

    policy = "authenticated"

    async def handle(self, ctx: Context, item: str, customer: str = "Ada", skus: list[str] | None = None) -> Order:
        assert ctx.actor.id is not None
        buyer = Customer(name=customer)
        await buyer.save()
        order = Order(item=item, owner_id=int(ctx.actor.id), customer_id=buyer.id)
        await order.save()
        for sku in skus or []:
            await Line(order_id=order.id, sku=sku).save()
        return order


class RenameOrder(Action):
    """Rename one of the caller's orders."""

    policy = "authenticated"

    async def handle(self, ctx: Context, order: Order, item: str) -> Order:
        order.item = item
        await order.save()
        return order


class ReassignOrder(Action):
    """Give an order to another owner."""

    policy = "shop.admin"

    async def handle(self, ctx: Context, order: Order, owner_id: int) -> Order:
        order.owner_id = owner_id
        await order.save()
        return order


class CancelOrder(Action):
    """Delete an order and its lines."""

    policy = "shop.admin"

    async def handle(self, ctx: Context, order: Order) -> dict[str, Any]:
        for line in await Line.where(order_id=order.id).get():
            await line.delete()
        await order.delete()
        return {"ok": True}


class ApproveOrder(Action):
    """Emit `order.approved` for an order."""

    policy = "authenticated"

    async def handle(self, ctx: Context, order: Order) -> dict[str, Any]:
        ctx.emit("order.approved", order)
        return {"ok": True}


class RaiseAlert(Action):
    """Emit `alerts.raised` with `text` in the caller's organization."""

    policy = "authenticated"

    async def handle(self, ctx: Context, text: str) -> dict[str, Any]:
        ctx.emit("alerts.raised", {"text": text})
        return {"ok": True}
