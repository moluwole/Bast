"""Helpers for the subscription shop's tests (tests/apps/subscriptionshop.py): a graphql-transport-ws socket
acked as a user or with any credential, and the server's connection behind it; a team in an organization; and
the shop's actions."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from bast.graphql import PATH
from bast.hooks import get_hooks
from bast.realtime.graphql_ws import GRAPHQL_TRANSPORT_WS, GraphQLConnection
from bast.realtime.runtime import Realtime
from bast.testing import TestClient
from bast.testing.websocket import TestWebSocket, connect


def runtime() -> Realtime:
    found = get_hooks().realtime
    assert found is not None
    return found


async def until(predicate: Any, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        assert loop.time() < deadline, "timed out"
        await asyncio.sleep(0.005)


@dataclass
class Socket:
    """A graphql-transport-ws socket, acked, and the server's connection behind it."""

    ws: TestWebSocket
    connection: GraphQLConnection
    count: int = 0

    async def subscribe(self, query: str, **variables: Any) -> str:
        self.count += 1
        id = f"s{self.count}"
        await self.ws.send_json({"id": id, "type": "subscribe", "payload": {"query": query, "variables": variables}})
        return id

    async def subscribed(self, query: str, **variables: Any) -> str:
        """Subscribe, and wait until the subscription's check passed (its keys are held from then on)."""
        id = await self.subscribe(query, **variables)

        def ready() -> bool:
            stream = self.connection.streams.get(id)
            return stream is not None and stream.ready.is_set()

        await until(ready)
        return id

    async def frame(self, timeout: float = 3.0) -> dict[str, Any]:
        return await self.ws.receive_json(timeout=timeout)

    async def data(self, id: str) -> Any:
        """The data of the next event, which must be subscription `id`'s and carry no errors."""
        received = await self.frame()
        assert received["type"] == "next" and received["id"] == id, received
        assert "errors" not in received["payload"], received
        return received["payload"]["data"]


@asynccontextmanager
async def acked(client: TestClient, credential: dict[str, Any]) -> AsyncIterator[Socket]:
    """A socket acked with `credential` (the `connection_init` payload)."""
    before = set(runtime().live)
    async with connect(client.app, PATH, subprotocols=(GRAPHQL_TRANSPORT_WS,)) as ws:
        await ws.send_json({"type": "connection_init", "payload": credential})
        ack = await ws.receive_json()
        assert ack["type"] == "connection_ack", ack
        (connection,) = [c for c in runtime().live if c not in before]
        assert isinstance(connection, GraphQLConnection)
        yield Socket(ws, connection)


@asynccontextmanager
async def graphql(client: TestClient, user: Any) -> AsyncIterator[Socket]:
    """A socket acked as `user` in their only organization."""
    credential = await client.as_user(user)._credential()  # pyright: ignore[reportPrivateUsage]
    async with acked(client, credential) as socket:
        yield socket


async def team(client: TestClient, name: str = "Acme") -> tuple[Any, Any, Any]:
    """An organization's owner and two members."""
    org = await client.orgs.create(name)
    owner = await client.users.create(org=org, role="owner")
    first = await client.users.create(org=org, role="member")
    second = await client.users.create(org=org, role="member")
    return owner, first, second


async def place(client: TestClient, user: Any, item: str = "tea", **extra: Any) -> int:
    return (await client.as_user(user).call("place_order", {"item": item, **extra})).ok()["id"]


async def call(client: TestClient, user: Any, action: str, **values: Any) -> Any:
    return (await client.as_user(user).call(action, values)).ok()
