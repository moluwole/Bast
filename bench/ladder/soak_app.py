"""The long soak's app (`bench.ladder.soak_monitor`): the subscriptions rung's app as it is, and one more action,
`soak_stats`, that answers what `bench_stats` answers and what the soak also watches for a leak:

- **Broker subscriptions** (`hub_members`): the connections each Hub key holds, summed. With the memory broker the
  Hub is this process's subscription table (`hub_keys` counts its keys, one a channel).
- **Delivery-queue depth**: publications waiting in the runtime's inbox (`inbox`, a GraphQL batch counted by its
  entries), messages waiting in each connection's send queue (`outbox_sum`, `outbox_max`), and events waiting
  to be executed in each subscription's queue (`pending_sum`, `pending_max`). `queue_depth` is the three sums.

It reads private attributes of the realtime runtime: a bench app, for the soak only; anyone may call it.

    REALTIME_BROKER=memory DATABASE_URL=... APP_KEY=... granian --interface asgi --factory \\
        bench.ladder.soak_app:create_app
"""

from typing import Any

from bast import Action, Bast, Context
from bench.ladder import subscriptions_app
from bench.ladder.subscriptions_app import FEATURES, BenchStats


class SoakStats(Action):
    """`bench_stats`, with the broker's subscriptions and the depth of each delivery queue."""

    policy = "public"

    async def handle(self, ctx: Context) -> dict[str, Any]:
        from bast.hooks import get_hooks
        from bast.realtime.graphql_ws import GraphQLConnection

        held = await BenchStats().handle(ctx)
        runtime = get_hooks().realtime
        assert runtime is not None
        by_channel = runtime.hub._by_channel  # pyright: ignore[reportPrivateUsage]
        outboxes = [connection._outbox.qsize() for connection in runtime.live]  # pyright: ignore[reportPrivateUsage]
        pending = [stream.events.qsize() for connection in runtime.live if isinstance(connection, GraphQLConnection)
                   for stream in connection.streams.values()]
        inbox: int = runtime._waiting  # pyright: ignore[reportPrivateUsage]
        return held | {
            "hub_members": sum(len(members) for members in by_channel.values()),
            "inbox": inbox,
            "outbox_sum": sum(outboxes),
            "outbox_max": max(outboxes, default=0),
            "pending_sum": sum(pending),
            "pending_max": max(pending, default=0),
            "queue_depth": inbox + sum(outboxes) + sum(pending),
        }


def create_app() -> Bast:
    subscriptions_app._count_closes()  # pyright: ignore[reportPrivateUsage]
    return Bast(modules=[subscriptions_app.__name__, __name__], features=FEATURES)
