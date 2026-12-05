"""A small app for `bast.testing`'s own tests (tests/testing): one model with every CRUD action, some
of them tools, a custom action marked as a tool, one left unmarked, a tool taking an object input
(whose REST key is an alias, so its GraphQL name is not `camel()` of it) and Decimal, datetime and UUID
values, and an internal-only action.

Built with features `database` and `mcp` only (no auth): every caller is anonymous, and the policies
let anyone through. It declares its model itself, so it is built with the `fresh_process` fixture:
importing it again registers the model, its policies and actions inside that test's registry snapshot.
"""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from bast import Action, Context, Model, field, policy
from bast._context import Actor


class Gizmo(Model):
    name: str = field(max_length=40)

    class Meta:
        global_model = True
        expose = ["list", "get", "create", "update", "delete"]
        tools = ["list", "get", "delete"]


@policy("gizmos.list")
@policy("gizmos.get")
@policy("gizmos.create")
@policy("gizmos.update")
@policy("gizmos.delete")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


class RenameGizmo(Action):
    """Rename a gizmo (a custom action on a record, served as a tool)."""

    policy = "gizmos.update"
    tool = True

    async def handle(self, ctx: Context, gizmo: Gizmo, name: str) -> Gizmo:
        gizmo.name = name
        await gizmo.save()
        return gizmo


class Shout(Action):
    """Shout the text back (not marked: REST and GraphQL serve it, the tool door does not)."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context, text: str) -> dict[str, str]:
        return {"text": text.upper()}


class Part(BaseModel):
    """One line of a price: REST sends the count as `qty`, GraphQL as `count` (from the field name)."""

    unit_price: Decimal
    count: int = Field(validation_alias="qty")


class PriceParts(Action):
    """Price some parts at a moment, for a reference (a tool: every door serves it)."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context, parts: list[Part], at: datetime, ref: UUID | None = None) -> dict[str, Any]:
        total = sum((part.unit_price * part.count for part in parts), Decimal("0"))
        return {"total": total, "at": at, "ref": None if ref is None else str(ref), "lines": len(parts)}


class CountGizmos(Action):
    """Count the gizmos (internal: only code runs it)."""

    policy = "gizmos.list"
    mutates = False
    internal = True

    async def handle(self, ctx: Context) -> dict[str, Any]:
        return {"count": await Gizmo.query().count(), "actor": ctx.actor.type}
