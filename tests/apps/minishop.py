"""A small Bast app for door tests: the shared shop models and actions, their policies, and two
standalone actions.

It declares no models of its own (ruling R7: the shop models live in `tests.support`), so a test
can evict it from `sys.modules` and build a fresh app inside its registry snapshot: importing it
again re-registers its policies and actions.
"""

from typing import Any

from bast import Action, Context, policy
from bast.app import Bast
from bast.context import Actor
from bast.settings import Settings
from tests.support.shop_actions import ApproveOrder, Checkout, CountOrders, CreateOrderNote
from tests.support.shop_models import Customer, Order

__all__ = ["ApproveOrder", "Checkout", "CountOrders", "CreateOrderNote", "Customer", "Order", "create_app"]

MANAGERS = frozenset({"owner", "admin"})


def _member(actor: Actor, record: Any | None) -> bool:
    """Anyone acting in an organization (a membership or an API key gives a role)."""
    return bool(actor.roles)


def _manager(actor: Actor, record: Any | None) -> bool:
    return bool(actor.roles & MANAGERS)


for _op in ("list", "get", "create", "update", "delete"):
    policy(f"customers.{_op}")(_member)
policy("orders.list")(_member)
policy("orders.get")(_member)
policy("orders.create")(_member)
policy("orders.approve")(_manager)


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
    return Bast(modules=[__name__], settings=settings)
