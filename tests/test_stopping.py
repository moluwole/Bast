"""An app that stops first lets the work cancelled calls left behind finish (17tnw2bwgrd)."""

import asyncio

import pytest

from bast import Bast
from bast._context import keep_until_done
from bast.cli import _closing  # pyright: ignore[reportPrivateUsage]
from bast.hooks import get_hooks
from bast.testing.lifespan import running


@pytest.mark.usefixtures("fresh_process")
@pytest.mark.parametrize("stopped", ["server", "command"])
async def test_an_app_that_stops_lets_what_was_left_behind_finish_first(stopped: str) -> None:
    """Before the modules' shutdown callbacks: they close what it may still need (the queue, the disks)."""
    order: list[str] = []
    release = asyncio.Event()

    async def entry() -> None:
        await release.wait()
        order.append("entry")

    async def close_queue() -> None:
        order.append("closed")

    app = Bast(features=[])
    hooks = get_hooks()
    hooks.shutdown = (*hooks.shutdown, close_queue)

    async def leave_behind() -> None:
        keep_until_done(asyncio.ensure_future(entry()), "An entry")
        asyncio.get_running_loop().call_soon(release.set)

    if stopped == "server":
        async with running(app):
            await leave_behind()
    else:
        await _closing(app, leave_behind())
    assert order == ["entry", "closed"]
