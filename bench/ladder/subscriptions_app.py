"""The app of the subscriptions rung: a `Tick` model that belongs to a `Board`, with GraphQL `created`, `updated`
and `deleted` subscriptions and a JSON event (`ticksPinged`), on SQLite, and the realtime door beside it for the
realtime phase. Every policy lets anyone through except where a mode of the rung needs otherwise; every event
still takes the delivery path: the re-read through the list scopes and the `get` policy, and, for a selection
with `board`, the relation load.

- **Refused groups.** `ticks.get` refuses the users from id `BENCH_REFUSED_FROM` on (read once, at import; unset:
  nobody is refused). They pass `ticks.list`, so they may subscribe to `tickCreated` and `tickUpdated`, but each
  event's re-read as them finds nothing: they cost a read per event and receive nothing.
- **The busy path.** `boards.get` waits `SLOW_BOARD_DELAY` seconds for the board `SLOW_BOARD_ID`, longer than the
  5 s a subscription may take to run one event: an event of a tick on that board, selected with its `board`,
  ends the subscription with `error`, code `busy`. The rung's other modes only use board `BOARD_ID`.
- **What the server holds.** `POST /api/bench-stats` answers the process's open realtime connections, Hub keys,
  the GraphQL subscriptions of those connections (and how many have passed their subscribe check), its asyncio
  tasks and open file descriptors, the connections it decided to close by close code (1013: too slow; 4408: idle), and its send queue
  and idle timeout. The close count wraps `BaseConnection.close_soon` (bench only): a connection decides once,
  so it is counted once (server shutdown's 1001s included; the rung compares counts before and after). The rung
  waits on it where it cannot tell from events (a refused socket receives nothing) and samples it in the soak.
  It is a bench app: anyone may call it.
- **Missed pushes.** A receiver group whose re-read of a published record fails or outlasts its bound misses
  that push, by design, and the server logs it. A filter on the `bast.realtime` logger (bench only) counts the
  groups each such warning names, and bench-stats answers the count as `missed_pushes`.

With `auth`, subscribers can be signed-in users: the setup step creates `--callers` users, then `--refused` more,
and prints an access token for each, so the rung can spread its sockets over that many distinct callers (receiver
groups).

    python -m bench.ladder.subscriptions_app [--callers N] [--refused R]   # create the tables of $DATABASE_URL,
        # the boards, N + R users; print {"tokens": [...], "refused_tokens": [...], "refused_from": N + 1}
    REALTIME_BROKER=memory DATABASE_URL=... APP_KEY=... BENCH_REFUSED_FROM=N+1 granian --interface asgi --factory \\
        bench.ladder.subscriptions_app:create_app
"""

import argparse
import asyncio
import json
import logging
import os
from collections import Counter
from typing import Any, Final, cast

from bast import Action, Bast, Context, Model, field, policy, realtime
from bast._context import Actor
from bast.subscriptions import subscription

BOARD_ID: Final = 1
"""The board every tick the rung creates belongs to, but in the busy mode."""
SLOW_BOARD_ID: Final = 2
"""The board whose `get` policy outlasts an event's bound (the busy mode)."""
SLOW_BOARD_DELAY: Final = 6.0
"""Seconds `boards.get` takes for `SLOW_BOARD_ID`: past the realtime runtime's 5 s per event."""
PINGED: Final = "ticks.pinged"
"""The JSON event (`ticksPinged`), checked with `ticks.list`."""

_REFUSED_FROM: Final = int(os.environ.get("BENCH_REFUSED_FROM", "0")) or None


class Board(Model):
    name: str = field(max_length=40)

    class Meta:
        expose = ["list", "get"]


class Tick(Model):
    n: int
    board: Board
    board_id: int

    class Meta:
        expose = ["list", "get", "create", "update", "delete"]
        subscriptions = ["created", "updated", "deleted"]


subscription(PINGED, policy="ticks.list")


@policy("ticks.list")
@policy("ticks.create")
@policy("ticks.update")
@policy("ticks.delete")
@policy("boards.list")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


@policy("ticks.get")
def _not_refused(actor: Actor, record: Any | None) -> bool:
    """Anyone but the users from `BENCH_REFUSED_FROM` on."""
    return _REFUSED_FROM is None or actor.type != "user" or actor.id is None or int(actor.id) < _REFUSED_FROM


@policy("boards.get")
async def _board(actor: Actor, record: Any | None) -> bool:
    """Anyone; the slow board takes `SLOW_BOARD_DELAY` seconds."""
    if record is not None and getattr(record, "id", None) == SLOW_BOARD_ID:
        await asyncio.sleep(SLOW_BOARD_DELAY)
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


class Ping(Action):
    """Emit the JSON event `ticks.pinged` with `{"n": n}` (published after the commit)."""

    policy = "public"
    mutates = True

    async def handle(self, ctx: Context, n: int) -> dict[str, Any]:
        ctx.emit(PINGED, {"n": n})
        return {"n": n}


_closes: Counter[str] = Counter()
"""Connections this process decided to close, by close code: one count per connection, at its first decision."""


def _count_closes() -> None:
    """Wrap `BaseConnection.close_soon` (once) to count each connection's close decision by its code. It decides
    once (`_closing` set), so a connection is counted once, whatever logs it writes on the way."""
    from bast.realtime.connection import BaseConnection

    original = BaseConnection.close_soon
    if getattr(original, "_bench_counted", False):
        return

    def close_soon(self: BaseConnection, code: int, reason: str) -> None:
        if not self.closing:
            _closes[str(code)] += 1
        original(self, code, reason)

    close_soon._bench_counted = True  # type: ignore[attr-defined]
    BaseConnection.close_soon = close_soon  # type: ignore[method-assign]


_missed: list[int] = [0]
"""Receiver-group pushes this process reported missed (`_per_group`'s warning: `total - delivered` of them)."""

MISSED_PUSH_MESSAGE: Final = "Realtime push on %s delivered to %d of %d receiver groups: the rest timed out or failed"
"""The warning `bast.realtime.runtime._per_group` logs when a publication missed some of its receiver groups. A
copy, matched exactly: `test_the_bench_app_counts_the_pushes_the_server_reports_missed` drives the real
`_per_group`, so it fails if the server's wording changes (and a starved run would then fail, not pass)."""


class _MissedPushes(logging.Filter):
    """Counts, from `_per_group`'s warning, the receiver groups each publication missed, and lets every record
    through. A filter rather than a handler: a handler on the logger would stop the warning reaching stderr
    (logging's last resort) when nothing else is configured, as in the bench server."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.msg == MISSED_PUSH_MESSAGE and isinstance(record.args, tuple) and len(record.args) == 3:
            _, delivered, total = record.args
            _missed[0] += int(cast("int", total)) - int(cast("int", delivered))
        return True


def _count_missed_pushes() -> None:
    """Add (once) the filter counting missed pushes to the `bast.realtime` logger, and let it see warnings."""
    realtime = logging.getLogger("bast.realtime")
    if any(isinstance(each, _MissedPushes) for each in realtime.filters):
        return
    realtime.addFilter(_MissedPushes())
    if not realtime.isEnabledFor(logging.WARNING):
        realtime.setLevel(logging.WARNING)


class BenchStats(Action):
    """What this process holds: realtime connections, Hub keys, GraphQL subscriptions of those connections
    (ready: past their subscribe check), its open file descriptors, the asyncio tasks of the process (a leak of a subscription's task
    outlives its connection, so it shows here, not in `streams`), the close decisions by code, and the send
    queue and idle timeout it runs with. For the rung only."""

    policy = "public"

    async def handle(self, ctx: Context) -> dict[str, Any]:
        from bast.hooks import get_hooks
        from bast.realtime.graphql_ws import GraphQLConnection

        runtime = get_hooks().realtime
        assert runtime is not None
        graphql = [connection for connection in runtime.live if isinstance(connection, GraphQLConnection)]
        streams = [stream for connection in graphql for stream in connection.streams.values()]
        return {
            "connections": len(runtime.live),
            "hub_keys": len(runtime.hub._by_channel),  # pyright: ignore[reportPrivateUsage]
            "streams": len(streams),
            "ready": sum(1 for stream in streams if stream.ready.is_set()),
            "tasks": len(asyncio.all_tasks()),
            "fds": len(os.listdir("/dev/fd")),  # the process's open file descriptors (sockets included)
            "closes": dict(_closes),
            "missed_pushes": _missed[0],
            "send_queue": runtime.settings.realtime_send_queue,
            "idle_timeout": runtime.settings.realtime_idle_timeout,
        }


FEATURES = ("database", "auth", "realtime")


def create_app() -> Bast:
    _count_closes()
    _count_missed_pushes()
    return Bast(modules=[__name__], features=FEATURES)


async def _setup(callers: int, refused: int = 0) -> dict[str, Any]:
    """Create the tables, the boards, `callers` users (ids 1..callers) and `refused` more after them; answer an
    access token for each, and the first refused id."""
    from sqlalchemy import text

    from bast.testing.database import create_tables
    from bench.ladder.seed import mint_token

    app = create_app()
    try:
        await create_tables(app.database.engine)
        async with app.database.engine.begin() as conn:
            await conn.execute(text("INSERT INTO boards (id, name) VALUES (:id, 'main'), (:slow, 'slow')"),
                               {"id": BOARD_ID, "slow": SLOW_BOARD_ID})
            for user_id in range(1, callers + refused + 1):
                # password_hash is a placeholder: the rung mints tokens directly and never signs in
                await conn.execute(
                    text("INSERT INTO users (id, email, password_hash, name, is_active) VALUES "
                         "(:id, :email, 'x', :name, true)"),
                    {"id": user_id, "email": f"caller{user_id}@ladder.test", "name": f"Caller {user_id}"},
                )
    finally:
        await app.database.engine.dispose()
    app_key = os.environ["APP_KEY"]
    return {
        "tokens": [mint_token(user_id, app_key) for user_id in range(1, callers + 1)],
        "refused_tokens": [mint_token(user_id, app_key) for user_id in range(callers + 1, callers + refused + 1)],
        "refused_from": callers + 1,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--callers", type=int, default=0, help="signed-in users to create (0: none)")
    parser.add_argument("--refused", type=int, default=0, help="more users, whom ticks.get refuses")
    arguments = parser.parse_args()
    print(json.dumps(asyncio.run(_setup(arguments.callers, arguments.refused))))
