"""`running`: a lifespan that fails, hangs or misanswers is an error, never an assert or a pending task."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, cast

import pytest

from bast import Bast
from bast.testing.lifespan import running

Scope = dict[str, Any]


def fake(app: Callable[[Scope, Callable[[], Awaitable[dict[str, Any]]], Callable[[dict[str, Any]], Awaitable[None]]], Awaitable[None]]) -> Bast:
    return cast(Bast, app)


async def test_failed_startup_raises() -> None:
    async def app(scope: Scope, receive: Callable[[], Awaitable[dict[str, Any]]], send: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
        await receive()
        await send({"type": "lifespan.startup.failed", "message": "no database"})

    with pytest.raises(RuntimeError, match="startup failed"):
        async with running(fake(app)):
            pass


async def test_startup_that_raises_is_reported() -> None:
    async def app(scope: Scope, receive: Callable[[], Awaitable[dict[str, Any]]], send: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
        await receive()
        raise ValueError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        async with running(fake(app)):
            pass


async def test_startup_timeout_cancels_the_task() -> None:
    cancelled = asyncio.Event()

    async def app(scope: Scope, receive: Callable[[], Awaitable[dict[str, Any]]], send: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with pytest.raises(RuntimeError, match="did not finish"):
        async with running(fake(app), timeout=0.1):
            pass
    assert cancelled.is_set()
