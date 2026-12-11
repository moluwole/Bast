"""The `realtime` feature: a WebSocket door at `PATH` through the same pipeline as REST, and server push to
channels. See `docs/features/realtime.md`."""

from enum import IntEnum
from typing import Final

PATH: Final = "/realtime"
"""Where the WebSocket door is served."""


class CloseCode(IntEnum):
    """The close codes the realtime door, and GraphQL subscriptions at /graphql (`bast.realtime.graphql_ws`),
    end a connection with."""

    GOING_AWAY = 1001
    """The server is shutting down."""
    TOO_BIG = 1009
    """A message over `REALTIME_MAX_MESSAGE_BYTES`."""
    SLOW_CLIENT = 1013
    """The client read too slowly: `REALTIME_SEND_QUEUE` messages were waiting for it."""
    BAD_MESSAGE = 4400
    """A binary frame, a first message that is not `auth`, a second `auth`, or an `auth` the door cannot use."""
    UNAUTHENTICATED = 4401
    """The `auth` message's credential was refused (GraphQL: `connection_init`'s, or a message before it was
    acknowledged)."""
    FORBIDDEN = 4403
    """The caller may not act in the organization the `auth` message named."""
    SUBPROTOCOL = 4406
    """GraphQL: the client did not offer the `graphql-transport-ws` subprotocol (accepted, then closed at once)."""
    TIMEOUT = 4408
    """No `auth` within `REALTIME_AUTH_TIMEOUT`, or no message within `REALTIME_IDLE_TIMEOUT`."""
    DUPLICATE_ID = 4409
    """GraphQL: a `subscribe` with the id of a subscription still running."""
    TOO_MANY_CONNECTIONS = 4429
    """The actor already holds `REALTIME_MAX_CONNECTIONS_PER_USER` connections in this process (GraphQL also:
    a second `connection_init`)."""
    EXPIRED = 4440
    """The access token expired."""
    REVOKED = 4441
    """The credential no longer authenticates: a revoked or rotated API key, a user signed out everywhere, a
    deactivated or deleted account."""
    REMOVED = 4442
    """The caller may no longer act in the organization: a member removed from it."""


from bast.realtime.channels import channel, publish, publish_record  # noqa: E402

__all__ = ["PATH", "CloseCode", "channel", "publish", "publish_record"]
