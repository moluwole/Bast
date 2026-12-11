"""The app of the subscriptions rung: one model, `Tick`, with a GraphQL `created` subscription, on SQLite, and
the realtime door beside it for the comparison. Everything is public, so no authentication is measured, but
every event still takes the delivery path: the re-read through the list scopes and the `get` policy.

    python -m bench.ladder.subscriptions_app            # create the tables of $DATABASE_URL
    REALTIME_BROKER=memory DATABASE_URL=... APP_KEY=... granian --interface asgi --factory \\
        bench.ladder.subscriptions_app:create_app
"""

import asyncio
from typing import Any

from bast import Action, Bast, Context, Model, policy, realtime
from bast._context import Actor


class Tick(Model):
    n: int

    class Meta:
        expose = ["list", "get", "create"]
        subscriptions = ["created"]


@policy("ticks.list")
@policy("ticks.get")
@policy("ticks.create")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


class Bump(Action):
    """Set a tick's `n` and tell the subscribers of its record channel (the realtime door's fan-out)."""

    policy = "public"
    mutates = True

    async def handle(self, ctx: Context, tick_id: int, n: int) -> dict[str, Any]:
        tick = await Tick.find(tick_id)
        assert tick is not None
        tick.n = n
        await tick.save()
        realtime.publish_record(tick, event="touched")
        return {"n": n}


FEATURES = ("database", "realtime")


def create_app() -> Bast:
    return Bast(modules=[__name__], features=FEATURES)


async def _create_tables() -> None:
    from bast.testing.database import create_tables

    app = create_app()
    try:
        await create_tables(app.database.engine)
    finally:
        await app.database.engine.dispose()


if __name__ == "__main__":
    asyncio.run(_create_tables())
