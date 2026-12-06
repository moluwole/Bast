"""How a publication reaches every process's connections: a `Broker` carries broker messages (plain JSON
objects, see `docs/features/realtime.md`) to each process's `deliver`.

`MemoryBroker` (`REALTIME_BROKER=memory`) delivers in this process only.
"""

import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

logger = logging.getLogger("bast.realtime")

type Deliver = Callable[[dict[str, Any]], Awaitable[None]]


class Broker(Protocol):
    """Built with the `deliver` it hands every message published (by any process) to."""

    async def start(self) -> None:
        """Begin receiving (a broker that needs a connection opens it here, in the app's lifespan)."""
        ...

    async def publish(self, message: dict[str, Any]) -> None:
        """Send `message` to every process; never raises for a broker that is down (it logs)."""
        ...

    async def close(self) -> None: ...


class MemoryBroker:
    """This process only: a message goes straight to `deliver` (`Realtime.receive`, which only queues it)."""

    def __init__(self, deliver: Deliver) -> None:
        self._deliver: Deliver | None = deliver

    async def start(self) -> None:
        pass

    async def publish(self, message: dict[str, Any]) -> None:
        if self._deliver is not None:
            await self._deliver(message)

    async def close(self) -> None:
        self._deliver = None
