"""Run an app's lifespan as an ASGI server does."""

import asyncio
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bast.app import Bast


@asynccontextmanager
async def running(app: "Bast", *, timeout: float = 10) -> AsyncGenerator[None]:
    """`app`'s lifespan, as an ASGI server runs it: started in a task of its own, shut down on exit.

    Raises `RuntimeError` if startup fails, answers oddly or takes longer than `timeout` seconds.
    """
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

    def last() -> str:
        return str(sent[-1]["type"]) if sent else ""

    async def abandon() -> None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    await inbox.put({"type": "lifespan.startup"})
    try:
        # Also wake if the app's lifespan ends without answering (it raised).
        waiter = asyncio.ensure_future(started.wait())
        await asyncio.wait({waiter, task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
    except BaseException:
        await abandon()
        raise
    if not started.is_set():
        await abandon()
        if task.done() and not task.cancelled() and task.exception() is not None:
            raise RuntimeError(f"lifespan startup raised: {task.exception()!r}") from task.exception()
        raise RuntimeError(f"lifespan startup did not finish within {timeout}s: {sent}")
    if last() != "lifespan.startup.complete":
        await abandon()
        raise RuntimeError(f"lifespan startup failed: {sent}")
    try:
        yield
    finally:
        await inbox.put({"type": "lifespan.shutdown"})
        try:
            await asyncio.wait_for(task, timeout=timeout)
        except TimeoutError:
            await abandon()
            raise RuntimeError(f"lifespan shutdown did not finish within {timeout}s: {sent}") from None
        if last() != "lifespan.shutdown.complete":
            raise RuntimeError(f"lifespan shutdown failed: {sent}")
