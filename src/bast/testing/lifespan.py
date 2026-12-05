"""Run an app's lifespan as an ASGI server does."""

import asyncio
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bast.app import Bast


@asynccontextmanager
async def running(app: "Bast") -> AsyncGenerator[None]:
    """`app`'s lifespan, as an ASGI server runs it: started in a task of its own, shut down on exit."""
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    sent: list[dict[str, Any]] = []
    started = asyncio.Event()

    async def receive() -> dict[str, Any]:
        return await inbox.get()

    async def send(message: Mapping[str, Any]) -> None:
        sent.append(dict(message))
        if message["type"].startswith("lifespan.startup."):
            started.set()

    task = asyncio.create_task(app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, receive, send))
    await inbox.put({"type": "lifespan.startup"})
    await asyncio.wait_for(started.wait(), timeout=10)
    assert sent[-1]["type"] == "lifespan.startup.complete", sent
    try:
        yield
    finally:
        await inbox.put({"type": "lifespan.shutdown"})
        await asyncio.wait_for(task, timeout=10)
        assert sent[-1]["type"] == "lifespan.shutdown.complete", sent
