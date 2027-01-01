"""The realtime door's test app (tests/realtime): built with `database`, `auth`, `organizations`, `audit` and
`realtime`, so connections are real users and API keys in real organizations.

- `Order`, an organization's row with an owner: `orders.get` lets the owner, or a member with the
  organization role "owner", read it; `orders.list` any signed-in caller, narrowed by a list scope to the
  caller's own orders unless they hold "owner".
- `place_order` (authenticated, mutating) saves an order owned by the caller; `admin_only` needs the role
  "owner"; `who_am_i` answers the caller; `boom` fails with an unexpected error; `limited` allows one call a
  minute.

It declares its model itself, so it is built with the `fresh_process` fixture.
"""

from datetime import UTC, datetime
from typing import Any, NotRequired, TypedDict

from pydantic import BaseModel

from bast import Action, Context, Model, field, policy
from bast._context import Actor
from bast.models.query import Query
from bast.policies import scope
from bast.rate_limits import RateLimit


class Order(Model):
    item: str = field(max_length=80)
    owner_id: int

    class Meta:
        expose = ["get", "list"]


class Crate(Model):
    """A record with a hidden field, held in a typed result."""

    label: str
    seal: str = field(hidden=True)

    class Meta:
        global_model = True


class CrateReport(TypedDict):
    crate: Crate
    note: NotRequired[str]


def _is_owner_role(actor: Actor) -> bool:
    return "owner" in actor.roles


@policy("orders.get")
def _can_read(actor: Actor, record: Any | None) -> bool:
    return record is not None and (actor.id == str(record.owner_id) or _is_owner_role(actor))


@policy("orders.list")
def _can_list(actor: Actor, record: Any | None) -> bool:
    return actor.type != "anonymous"


@scope(Order)
def _own_orders(actor: Actor, query: Query[Order]) -> Query[Order]:
    if _is_owner_role(actor) or actor.id is None:
        return query
    return query.where(owner_id=int(actor.id)) if actor.id.isdigit() else query.where(owner_id=-1)


@policy("shop.admin")
def _admin(actor: Actor, record: Any | None) -> bool:
    return _is_owner_role(actor)


class PlaceOrder(Action):
    """Save an order owned by the calling user."""

    policy = "authenticated"

    async def handle(self, ctx: Context, item: str) -> Order:
        assert ctx.actor.id is not None
        order = Order(item=item, owner_id=int(ctx.actor.id) if ctx.actor.type == "user" else 0)
        await order.save()
        return order


class AdminOnly(Action):
    """Only an organization owner may run it."""

    policy = "shop.admin"

    async def handle(self, ctx: Context) -> dict[str, Any]:
        return {"ok": True}


class WhoAmI(Action):
    """Who is calling, and in which organization."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> dict[str, Any]:
        return {"type": ctx.actor.type, "id": ctx.actor.id, "roles": sorted(ctx.actor.roles), "organization_id": ctx.organization_id}


class ShowCrate(Action):
    """A typed result: a TypedDict holding a record with a hidden field."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> CrateReport:
        now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        report: Any = {"crate": Crate(id=3, label="tea", seal="wax-seal", created_at=now, updated_at=now), "extra": "undeclared"}
        return report


class Tally(BaseModel):
    count: int


class MiscountTally(Action):
    """Declared to return a model, returns a plain dict: refused, never dumped by inference."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> Tally:
        value: Any = {"count": 1, "leaked_key": "inferred-value"}
        return value


class Boom(Action):
    """Fails with an error no client may see."""

    policy = "authenticated"
    mutates = False

    async def handle(self, ctx: Context) -> None:
        raise RuntimeError("secret internals")


class Limited(Action):
    """One call a minute per caller."""

    policy = "authenticated"
    mutates = False
    rate_limits = (RateLimit("1/minute"),)

    async def handle(self, ctx: Context) -> dict[str, Any]:
        return {"ok": True}


class WhereAmI(Action):
    """The organization a signed-in caller acts in."""

    policy = "authenticated"
    mutates = False

    async def handle(self, ctx: Context) -> dict[str, Any]:
        return {"actor": ctx.actor.id, "organization_id": ctx.organization_id, "roles": sorted(ctx.actor.roles)}


class Hidden(Action):
    """Only code may run it."""

    policy = "authenticated"
    internal = True

    async def handle(self, ctx: Context) -> None:
        return None


# --- push ----------------------------------------------------------------------------------------

from bast import realtime  # noqa: E402

realtime.channel("alerts", policy="alerts.read")
realtime.channel("lobby", policy="public")


@policy("alerts.read")
def _read_alerts(actor: Actor, record: Any | None) -> bool:
    return _is_owner_role(actor)


class Announce(Action):
    """Publish `text` on the alerts channel of the caller's organization."""

    policy = "authenticated"

    async def handle(self, ctx: Context, text: str, fail: bool = False) -> dict[str, Any]:
        realtime.publish("alerts", {"text": text})
        if fail:
            raise RuntimeError("rolled back")
        return {"ok": True}


class Shout(Action):
    """Publish on the lobby, open to anyone in the organization (and to anonymous connections in none)."""

    policy = "public"

    async def handle(self, ctx: Context, text: str) -> dict[str, Any]:
        realtime.publish("lobby", {"text": text})
        return {"ok": True}


class Reassign(Action):
    """Give an order to another owner and tell its subscribers."""

    policy = "shop.admin"

    async def handle(self, ctx: Context, order: Order, owner_id: int) -> Order:
        order.owner_id = owner_id
        await order.save()
        realtime.publish_record(order)
        return order


class Touch(Action):
    """Tell an order's subscribers it changed (any signed-in caller)."""

    policy = "authenticated"

    async def handle(self, ctx: Context, order_id: int) -> dict[str, Any]:
        order = await Order.find(order_id)
        assert order is not None
        realtime.publish_record(order, event="touched")
        return {"ok": True}


class Cancel(Action):
    """Delete an order and tell its subscribers."""

    policy = "shop.admin"

    async def handle(self, ctx: Context, order: Order) -> dict[str, Any]:
        await order.delete()
        realtime.publish_record(order, event="deleted")
        return {"ok": True}


class Nap(Action):
    """Take `seconds` to answer (a call still running when the connection closes)."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context, seconds: float) -> dict[str, Any]:
        import asyncio

        await asyncio.sleep(seconds)
        return {"slept": seconds}
