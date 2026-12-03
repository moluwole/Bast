"""An app without organizations (tests/test_organizations_off.py): the shared shop models served
to anyone, and a public action.

It declares no models of its own (ruling R7), so a test can evict it from `sys.modules` and build
a fresh app: importing it again re-registers its policies and actions.
"""

from typing import Any

from bast import Action, Context, policy
from bast._context import Actor
from tests.support.shop_models import Customer

__all__ = ["Customer", "Ping"]


def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


for _op in ("list", "get", "create", "update", "delete"):
    policy(f"customers.{_op}")(_anyone)
for _name in ("orders.list", "orders.get", "orders.create", "orders.approve"):
    policy(_name)(_anyone)


class Ping(Action):
    """Reply to a ping."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> dict[str, Any]:
        return {"organization_id": ctx.organization_id}
