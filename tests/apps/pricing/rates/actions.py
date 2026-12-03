"""An action two packages deep, found only by importing the app package recursively."""

from bast import Action, Context


class CurrentRate(Action):
    """The current rate."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> int:
        return 7
