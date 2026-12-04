"""A small Bast app for door tests: the shared shop models and actions, their policies, two
standalone actions, and a hand-written list of order items (so `Order.items` is served as a
has-many relation; OrderItem itself declares no `Meta.expose`).

It declares no models of its own (ruling R7: the shop models live in `tests.support`), so a test
can evict it from `sys.modules` and build a fresh app inside its registry snapshot: importing it
again re-registers its policies and actions.
"""

from typing import Any

from bast import Action, Context, policy
from bast.app import Bast
from bast.auth.models import User
from bast._context import Actor
from bast.settings import Settings
from tests.conftest import ALL_FEATURES  # the five features the door tests run with (`jobs` stays off)
from tests.support.shop_actions import ApproveOrder, Checkout, CountOrders, CreateOrderNote
from bast.models.query import Page
from tests.support.shop_models import Customer, Order, OrderItem

__all__ = [
    "ApproveOrder",
    "Checkout",
    "CountOrders",
    "CreateOrderNote",
    "Customer",
    "ListOrderItems",
    "Me",
    "Order",
    "OrderItem",
    "create_app",
]

MANAGERS = frozenset({"owner", "admin"})


def _member(actor: Actor, record: Any | None) -> bool:
    """Anyone acting in an organization (a membership or an API key gives a role)."""
    return bool(actor.roles)


def _user(actor: Actor, record: Any | None) -> bool:
    return actor.type == "user"


def _manager(actor: Actor, record: Any | None) -> bool:
    return bool(actor.roles & MANAGERS)


for _op in ("list", "get", "create", "update", "delete"):
    policy(f"customers.{_op}")(_member)
policy("orders.list")(_member)
policy("orders.get")(_member)
policy("orders.create")(_member)
policy("orders.approve")(_manager)
policy("order_items.list")(_member)
policy("users.me")(_user)


class ListOrderItems(Action):
    """List order items."""

    policy = "order_items.list"
    mutates = False
    crud_op = "list"
    resource = OrderItem

    async def handle(self, ctx: Context, first: int | None = None, after: str | None = None) -> Page[OrderItem]:
        return await OrderItem.query().paginate(first=first, after=after)


class Me(Action):
    """The calling user (a built-in auth model: its password hash must never be served)."""

    policy = "users.me"
    mutates = False

    async def handle(self, ctx: Context) -> User:
        assert ctx.actor.id is not None
        return await User.find_or_fail(int(ctx.actor.id))


class Ping(Action):
    """Reply to a ping."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context, message: str = "pong") -> dict[str, Any]:
        return {"reply": message, "organization_id": ctx.organization_id, "actor": ctx.actor.type}


class Explode(Action):
    """Fail with an unexpected error."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> None:
        raise RuntimeError("secret-detail-1234 from the database layer")


def create_app(settings: Settings | None = None) -> Bast:
    return Bast(modules=[__name__], features=ALL_FEATURES, settings=settings)
