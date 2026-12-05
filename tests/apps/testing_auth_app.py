"""A small app for `bast.testing`'s acting tests (tests/testing/test_acting.py): built with `auth` and
(usually) `organizations`, so callers are real users and API keys.

- `who_am_i` (policy `authenticated`, a tool): who the action ran as, and in which organization.
- `Memo`, an organization's row with an owner: `write_memo` (a tool) stores the caller as its owner,
  and `memos.get` lets only that owner read it, by comparing the actor's id with `owner_id`. Called
  through every door, it fails if one door's actor id is spelled differently from another's.

It declares its model itself, so it is built with the `fresh_process` fixture.
"""

from typing import Any

from bast import Action, Context, Model, field, policy
from bast._context import Actor


class Memo(Model):
    text: str = field(max_length=80)
    owner_id: int

    class Meta:
        expose = ["get"]
        tools = ["get"]


@policy("memos.get")
def _owner(actor: Actor, record: Any | None) -> bool:
    return record is not None and actor.id == str(record.owner_id)


class WhoAmI(Action):
    """Who is calling, and in which organization."""

    policy = "authenticated"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> dict[str, Any]:
        actor = ctx.actor
        return {
            "type": actor.type,
            "id": actor.id,
            "roles": sorted(actor.roles),
            "organization_id": ctx.organization_id,
        }


class WriteMemo(Action):
    """Write a memo owned by the calling user."""

    policy = "authenticated"
    tool = True

    async def handle(self, ctx: Context, text: str) -> Memo:
        assert ctx.actor.id is not None
        memo = Memo(text=text, owner_id=int(ctx.actor.id))
        await memo.save()
        return memo
