"""The Mayventory shape (tests/test_stamps_doors.py, 17tnw2bu95x): an abstract base composing `SoftDelete`
and `UserStamps` with its own `is_test` column, with a global child (`StampedPart`) and a tenant child (`StampedBin`), each served on every door
with every CRUD operation (as an MCP tool too), plus `restore_stamped_part` and `restore_stamped_bin`, which bring a
soft-deleted row back. Built with `auth` and `organizations`, so its callers are real users; every policy lets a
user in.

It declares its models itself, so it is built with the `fresh_process` fixture.
"""

from typing import Any

from bast import Action, Context, SoftDelete, field, policy
from bast._context import Actor
from bast.auth import UserStamps

OPERATIONS = ["list", "get", "create", "update", "delete"]


class Stamped(SoftDelete, UserStamps, abstract=True):
    """Every model's base: soft delete, both stamps and the app's own `is_test` column."""

    name: str = field(max_length=40)
    is_test: bool = False


class StampedPart(Stamped):
    class Meta:
        global_model = True
        expose = OPERATIONS
        tools = OPERATIONS


class StampedBin(Stamped):
    class Meta:
        expose = OPERATIONS
        tools = OPERATIONS


class RestoreStampedPart(Action):
    """Bring a soft-deleted part back."""

    policy = "stamped_parts.update"
    tool = True

    async def handle(self, ctx: Context, part: int) -> dict[str, int]:
        await (await StampedPart.only_deleted().where(id=part).first_or_fail()).restore()
        return {"restored": part}


class RestoreStampedBin(Action):
    """Bring a soft-deleted bin back."""

    policy = "stamped_bins.update"
    tool = True

    async def handle(self, ctx: Context, bin: int) -> dict[str, int]:
        await (await StampedBin.only_deleted().where(id=bin).first_or_fail()).restore()
        return {"restored": bin}


def _user(actor: Actor, record: Any | None) -> bool:
    return actor.type == "user"


for _plural in ("stamped_parts", "stamped_bins"):
    for _op in OPERATIONS:
        policy(f"{_plural}.{_op}")(_user)
