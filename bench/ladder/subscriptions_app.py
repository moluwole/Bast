"""The app of the subscriptions rung: a `Tick` model that belongs to a `Board`, with a GraphQL `created`
subscription, on SQLite, and the realtime door beside it for the realtime phase. Every policy lets anyone
through, so no refusal is measured, but every event still takes the delivery path: the re-read through the list
scopes and the `get` policy, and, for a selection with `board`, the relation load.

With `auth`, subscribers can be signed-in users: the setup step creates `--callers` users and prints an access
token for each, so the rung can spread its sockets over that many distinct callers (receiver groups).

    python -m bench.ladder.subscriptions_app [--callers N]   # create the tables of $DATABASE_URL, a board,
                                                              # N users; print {"tokens": [...]}
    REALTIME_BROKER=memory DATABASE_URL=... APP_KEY=... granian --interface asgi --factory \\
        bench.ladder.subscriptions_app:create_app
"""

import argparse
import asyncio
import json
import os
from typing import Any

from bast import Action, Bast, Context, Model, field, policy, realtime
from bast._context import Actor

BOARD_ID = 1
"""The board every tick the rung creates belongs to."""


class Board(Model):
    name: str = field(max_length=40)

    class Meta:
        expose = ["list", "get"]


class Tick(Model):
    n: int
    board: Board
    board_id: int

    class Meta:
        expose = ["list", "get", "create"]
        subscriptions = ["created"]


@policy("ticks.list")
@policy("ticks.get")
@policy("ticks.create")
@policy("boards.list")
@policy("boards.get")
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


FEATURES = ("database", "auth", "realtime")


def create_app() -> Bast:
    return Bast(modules=[__name__], features=FEATURES)


async def _setup(callers: int) -> list[str]:
    """Create the tables, the board and `callers` users (ids 1..callers); answer an access token for each."""
    from sqlalchemy import text

    from bast.testing.database import create_tables
    from bench.ladder.seed import mint_token

    app = create_app()
    try:
        await create_tables(app.database.engine)
        async with app.database.engine.begin() as conn:
            await conn.execute(text("INSERT INTO boards (id, name) VALUES (:id, 'main')"), {"id": BOARD_ID})
            for user_id in range(1, callers + 1):
                # password_hash is a placeholder: the rung mints tokens directly and never signs in
                await conn.execute(
                    text("INSERT INTO users (id, email, password_hash, name, is_active) VALUES "
                         "(:id, :email, 'x', :name, true)"),
                    {"id": user_id, "email": f"caller{user_id}@ladder.test", "name": f"Caller {user_id}"},
                )
    finally:
        await app.database.engine.dispose()
    app_key = os.environ["APP_KEY"]
    return [mint_token(user_id, app_key) for user_id in range(1, callers + 1)]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--callers", type=int, default=0, help="signed-in users to create (0: none)")
    print(json.dumps({"tokens": asyncio.run(_setup(parser.parse_args().callers))}))
