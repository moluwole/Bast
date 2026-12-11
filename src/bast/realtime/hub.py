"""The connections one process holds: counted per actor (`REALTIME_MAX_CONNECTIONS_PER_USER`), found by actor
for a re-check and by channel for a push (a realtime channel, or a GraphQL subscription's `gql/...` key, which
no channel name can be; an index, so a publication costs its subscribers, not every
connection), and closed together when the app shuts down."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from bast.realtime.connection import BaseConnection

type ActorKey = tuple[str, str]
"""Who a connection counts against: (actor type, actor id); anonymous connections by ("anonymous", address)."""


class Hub:
    """This process's open, authenticated connections."""

    def __init__(self, max_per_actor: int) -> None:
        self._max = max_per_actor
        self._by_actor: dict[ActorKey, set["BaseConnection"]] = {}
        self._by_channel: dict[str, set["BaseConnection"]] = {}

    def admit(self, key: ActorKey, connection: "BaseConnection") -> bool:
        """Count `connection` against `key`; False (and nothing counted) when `key` is at the limit."""
        held = self._by_actor.setdefault(key, set())
        if len(held) >= self._max:
            if not held:
                del self._by_actor[key]
            return False
        held.add(connection)
        return True

    def remove(self, key: ActorKey, connection: "BaseConnection") -> None:
        """Forget `connection`: its count and its subscriptions."""
        for channel in list(connection.subscriptions):
            self.unsubscribe(channel, connection)
        held = self._by_actor.get(key)
        if held is None:
            return
        held.discard(connection)
        if not held:
            del self._by_actor[key]

    def connections(self) -> list["BaseConnection"]:
        """Every connection, in no particular order."""
        return [connection for held in self._by_actor.values() for connection in held]

    def of_actor(self, actor_type: str, actor_id: str) -> list["BaseConnection"]:
        return list(self._by_actor.get((actor_type, actor_id), ()))

    def subscribe(self, channel: str, connection: "BaseConnection") -> None:
        self._by_channel.setdefault(channel, set()).add(connection)

    def unsubscribe(self, channel: str, connection: "BaseConnection") -> None:
        held = self._by_channel.get(channel)
        if held is None:
            return
        held.discard(connection)
        if not held:
            del self._by_channel[channel]

    def subscribers(self, channel: str) -> set["BaseConnection"]:
        """The connections subscribed to `channel` (a copy)."""
        return set(self._by_channel.get(channel, ()))

    def has_subscribers(self, channel: str) -> bool:
        return channel in self._by_channel
