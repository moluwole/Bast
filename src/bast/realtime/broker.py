"""How a publication reaches every process's connections: a `Broker` carries broker messages (plain JSON
objects, see `docs/features/realtime.md`) to each process's `deliver`.

`MemoryBroker` (`REALTIME_BROKER=memory`) delivers in this process only; `RedisBroker` (`REALTIME_BROKER=redis`)
to every process subscribed to the app's Redis pub/sub channel.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Final, Protocol, cast

from bast import _json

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


class RedisBroker:
    """Every process (`REALTIME_BROKER=redis`): a publication is one `PUBLISH` on `channel`, and each
    process's one subscriber task hands every message on it to `deliver`. Pub/sub keeps nothing: a process
    not subscribed at that moment (starting, or reconnecting after Redis went away) misses it. A Redis that
    cannot be reached is logged, never raised: a publish is dropped, and the subscriber retries with backoff.
    Needs the `Bast[realtime]` extra and the app's lifespan (which `start`s it)."""

    def __init__(self, url: str, channel: str, deliver: Deliver, *, timeout: float = 2.0) -> None:
        import redis.asyncio as aioredis

        self._channel = channel
        self._deliver = deliver
        self._timeout = timeout
        self._redis: Any = aioredis.from_url(url, socket_connect_timeout=timeout, health_check_interval=30)
        self._listener: asyncio.Task[None] | None = None
        self._subscribed = asyncio.Event()

    async def start(self) -> None:
        """Start the subscriber, waiting (at most the connect timeout) until it is subscribed."""
        if self._listener is None:
            self._listener = asyncio.create_task(self._listen())
        try:
            await asyncio.wait_for(self._subscribed.wait(), self._timeout)
        except TimeoutError:
            logger.warning("Realtime: not yet subscribed to Redis; publications are missed until it is")

    async def publish(self, message: dict[str, Any]) -> None:
        from redis.exceptions import RedisError

        try:
            await self._redis.publish(self._channel, _json.dumps(message))
        except (RedisError, OSError) as exc:
            logger.warning(
                "Realtime: a publication was dropped, Redis could not be reached (%s)", type(exc).__name__
            )

    async def close(self) -> None:
        if self._listener is not None:
            self._listener.cancel()
            await asyncio.gather(self._listener, return_exceptions=True)
            self._listener = None
        await self._redis.aclose()

    async def _listen(self) -> None:
        from redis.exceptions import RedisError

        backoff = _BACKOFF_FIRST
        while True:
            pubsub = self._redis.pubsub(ignore_subscribe_messages=True)
            try:
                await pubsub.subscribe(self._channel)
                self._subscribed.set()
                backoff = _BACKOFF_FIRST
                async for received in pubsub.listen():
                    await self._handle(received)
            except (RedisError, OSError) as exc:
                self._subscribed.clear()
                logger.warning(
                    "Realtime: Redis subscription lost (%s); retrying in %.1f s", type(exc).__name__, backoff
                )
            except Exception:  # anything else must not end the subscriber for good (CancelledError still does)
                self._subscribed.clear()
                logger.exception("Realtime: the Redis subscriber failed; retrying in %.1f s", backoff)
            finally:
                try:
                    await pubsub.aclose()
                except Exception:
                    pass
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, _BACKOFF_MAX)

    async def _handle(self, received: dict[str, Any]) -> None:
        if received.get("type") != "message":
            return
        try:
            message = _json.loads(received["data"])
        except (_json.JSONDecodeError, KeyError, TypeError):
            logger.warning("Realtime: ignored a message on the Redis channel that is not a broker message")
            return
        if not isinstance(message, dict):
            return
        try:
            await self._deliver(cast(dict[str, Any], message))
        except Exception:
            logger.exception("Realtime: delivering a message from Redis failed")


_BACKOFF_FIRST: Final = 0.5
_BACKOFF_MAX: Final = 10.0
