"""An app with auth but no organizations (tests/auth/test_global_roles.py): one action guarded by
the app-wide "editor" role. It declares no models (ruling R7)."""

from typing import Any

from bast import Action, Context, policy
from bast._context import Actor

__all__ = ["Publish"]


@policy("articles.publish")
def _editors(actor: Actor, record: Any | None) -> bool:
    return actor.has_role("editor")


class Publish(Action):
    """Publish an article (editors only)."""

    policy = "articles.publish"
    mutates = False

    async def handle(self, ctx: Context) -> dict[str, Any]:
        return {"actor_type": ctx.actor.type, "roles": sorted(ctx.actor.roles)}
