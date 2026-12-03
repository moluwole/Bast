"""What one rung 2 request costs the database, Bast against its FastAPI twin.

Rung 2 (`database` only) has no caller step and no audit log, so a request is the action alone:
both apps check out one connection, run one transaction and send the same statements. These counts
are pinned so a change that adds a round trip (a second transaction, an extra checkout, a refetch)
fails here rather than as a few percent on the benchmark.
"""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import ASGIApp

from tests.bench.test_ladder_parity import Ladder, ladder  # noqa: F401  # the fixture


@dataclass
class Cost:
    checkouts: int = 0
    begins: int = 0
    commits: int = 0
    rollbacks: int = 0
    statements: list[str] = field(default_factory=lambda: [])

    @property
    def shape(self) -> tuple[int, int, int, list[str]]:
        """Checkouts, transactions begun, transactions ended, and each statement's first word."""
        return self.checkouts, self.begins, self.commits + self.rollbacks, self.statements


@contextmanager
def counting(engine: AsyncEngine) -> Generator[Cost]:
    cost = Cost()
    sync_engine = engine.sync_engine
    listeners: list[tuple[Any, str, Any]] = [
        (sync_engine.pool, "checkout", lambda *_: setattr(cost, "checkouts", cost.checkouts + 1)),
        (sync_engine, "begin", lambda *_: setattr(cost, "begins", cost.begins + 1)),
        (sync_engine, "commit", lambda *_: setattr(cost, "commits", cost.commits + 1)),
        (sync_engine, "rollback", lambda *_: setattr(cost, "rollbacks", cost.rollbacks + 1)),
        (sync_engine, "before_cursor_execute", lambda *args: cost.statements.append(args[2].split(None, 1)[0])),
    ]
    for target, name, listener in listeners:
        event.listen(target, name, listener)
    try:
        yield cost
    finally:
        for target, name, listener in listeners:
            event.remove(target, name, listener)


async def cost_of(app: ASGIApp, engine: AsyncEngine, method: str, path: str) -> Cost:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        await client.get("/api/orders?first=1")  # warm: first use builds what later requests reuse
        with counting(engine) as cost:
            response = await client.request(method, path)
    assert response.status_code == 200, response.text
    assert engine.sync_engine.pool.checkedout() == 0  # pyright: ignore[reportAttributeAccessIssue]
    return cost


REQUESTS = {
    "list": ("GET", "/api/orders?first=25", (1, 1, 1, ["SELECT"])),
    "approve": ("POST", "/api/orders/7/approve", (1, 1, 1, ["SELECT", "UPDATE"])),
}


@pytest.mark.parametrize("rung", [2])
@pytest.mark.parametrize("request_name", sorted(REQUESTS))
async def test_rung_two_request_costs_what_fastapi_s_does(rung: int, request_name: str, ladder: Ladder) -> None:
    method, path, expected = REQUESTS[request_name]
    await ladder.reset()
    bast = await cost_of(ladder.bast, ladder.bast.database.engine, method, path)
    await ladder.reset()
    twin = await cost_of(ladder.fastapi, ladder.fastapi.state.engine, method, path)  # pyright: ignore[reportAttributeAccessIssue,reportUnknownArgumentType,reportUnknownMemberType]
    assert bast.shape == expected
    assert bast.shape == twin.shape
