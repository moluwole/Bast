"""`GET /ready`: whether the database and the Redis queue answer, and nothing about what failed.

The answer is exactly 200 `{"status": "ready"}` or 503 `{"status": "unavailable"}`, never cached. Which
check failed, and why, goes to the log by class name only: an exception's message can carry a connection URL.

Requests that arrive while the checks are running share that one run (the endpoint is unauthenticated, so callers
cannot make it do dependency work or log a warning for each of them); once it finishes nothing is kept."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from sqlalchemy import text
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from bast.rest import json_response

if TYPE_CHECKING:
    from bast.app import Bast

logger = logging.getLogger("bast.health")

NO_STORE = {"Cache-Control": "no-store"}


def ready_route(app: "Bast") -> Route:
    """The `GET /ready` route. The checks are chosen now, from the app's features and queue driver; what they
    check (the engine, the queue driver) is read when the request arrives, since those install later."""
    checks: dict[str, Callable[[], Awaitable[None]]] = {}
    if "database" in app.features:
        checks["database"] = lambda: _database(app)
    if "jobs" in app.features and app.settings.queue_driver == "redis":
        checks["redis"] = _redis
    timeout = app.settings.ready_timeout

    flight: asyncio.Task[bool] | None = None

    async def run_checks() -> bool:
        """Run every check once; True if any failed (one warning per failing check)."""
        results = await asyncio.gather(*(_run(check, timeout) for check in checks.values()), return_exceptions=True)
        for result in results:
            if isinstance(result, asyncio.CancelledError):  # not a failed check: the request is being cancelled
                raise result
        failed = False
        for name, result in zip(checks, results, strict=True):
            if result is not None:
                failed = True
                logger.warning("Readiness check %s failed: %s", name, type(result).__name__)  # class name only
        return failed

    def landed(task: asyncio.Task[bool]) -> None:
        nonlocal flight
        if flight is task:
            flight = None

    async def ready(request: Request) -> Response:
        nonlocal flight
        if flight is None or flight.done() or flight.get_loop() is not asyncio.get_running_loop():
            flight = asyncio.ensure_future(run_checks())
            flight.add_done_callback(landed)
        # Shielded: a waiter that goes away (the first included) must not cancel the run the others wait on.
        failed = await asyncio.shield(flight)
        if failed:
            return json_response({"status": "unavailable"}, 503, NO_STORE)
        return json_response({"status": "ready"}, 200, NO_STORE)

    return Route("/ready", ready, methods=["GET"])


async def _run(check: Callable[[], Awaitable[None]], timeout: float) -> None:
    async with asyncio.timeout(timeout):
        await check()


async def _database(app: "Bast") -> None:
    async with app.database.engine.connect() as connection:
        await connection.execute(text("SELECT 1"))


async def _redis() -> None:
    from bast.jobs.runtime import runtime

    await runtime().driver.ping()
