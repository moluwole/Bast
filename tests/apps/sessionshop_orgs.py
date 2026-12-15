"""The session shop's one action for apps with `organizations`: `who_am_i_in`, which takes its organization from
an argument (`organization_argument`), so it is served only where organizations are."""

from typing import Any

from bast import Action, Context


class WhoAmIIn(Action):
    """`who_am_i`, in the organization its `organization_id` argument names (not the header)."""

    policy = "authenticated"
    mutates = False
    tool = True
    organization_argument = "organization_id"

    async def handle(self, ctx: Context, organization_id: int) -> dict[str, Any]:
        actor = ctx.actor
        return {
            "type": actor.type,
            "id": actor.id,
            "roles": sorted(actor.roles),
            "organization_id": ctx.organization_id,
            "credential_id": ctx.credential_id,
        }
