"""The Ping action: served by REST and GraphQL, and run through the one action pipeline."""

from bast import Action, Context


class Ping(Action):
    """Answer that the app is up; this text is its description in the API."""

    policy = "public"

    async def handle(self, ctx: Context) -> dict[str, bool]:
        return {"ok": True}
