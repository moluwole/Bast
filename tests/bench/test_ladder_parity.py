"""The benchmark ladder: at every rung the Bast app and the FastAPI app answer the same requests with
the same status and body, and leave the same rows (and events) behind.

For each rung and each app the database is seeded afresh (identical rows, identical timestamps), the
rung's requests run in order, and what came back and what changed are compared. (An approve changes
state, so the two apps cannot take turns on one request: each gets its own identical start.) The
one value that cannot be equal is the `updated_at` an approve stamps with the current time; the
test checks it moved and compares the rest.

At rung 6 an approve also queues a `notify_customer` job. After the requests each side runs what it
queued: Bast its memory queue (`run_pending`), the FastAPI twin each recorded `enqueue` call through
the Celery task, in process (`apply`: no broker, no Redis). Then the audit rows and what the job did
(`common.NOTIFIED`) are compared too.
"""

import json
import os
from base64 import urlsafe_b64encode
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.types import ASGIApp

from bast import Bast, Settings
from bast.audit import redact
from bast.database import engine as bast_db
from bast.jobs import run_pending
from bast.models import registry
from bench.ladder import bast_app, celery_app, common, fastapi_app
from bench.ladder.seed import seed

APP_KEY = "ladder-parity-secret-key-at-least-32-bytes"
LIST_ORDERS = 30
APPROVE_ORDERS = 10
BIG_ORDER = LIST_ORDERS + 1
POOL_ORDER = common.APPROVE_FIRST_ID
MISSING = 987_654
SEED_UPDATED = "2026-01-01T00:00:00Z"
LADDER_DATABASES = frozenset({"postgresql", "sqlite"})
"""Where the ladder's seed SQL runs: the benchmark is Postgres-only by design; SQLite is the default suite."""


@dataclass(frozen=True)
class Request:
    name: str
    method: str
    path: str
    status: int
    headers: dict[str, str] = field(default_factory=lambda: {})
    json: Any = None


@dataclass(frozen=True)
class Outcome:
    responses: list[tuple[int, Any]]
    orders: list[Any]
    audit: list[Any]
    events: tuple[int, list[int]]
    notified: tuple[int, list[int]]


def cursor(order_id: int) -> str:
    return urlsafe_b64encode(json.dumps({"id": order_id}, separators=(",", ":")).encode()).decode().rstrip("=")


def quote_requests() -> list[Request]:
    return [
        Request("quote", "POST", "/api/quote", 200, json={"symbol": "BAST", "quantity": 3}),
        Request("zero quantity", "POST", "/api/quote", 422, json={"symbol": "BAST", "quantity": 0}),
        Request("extra field", "POST", "/api/quote", 422, json={"symbol": "BAST", "quantity": 1, "note": "x"}),
        Request("empty body", "POST", "/api/quote", 422, json={}),
    ]


def open_requests() -> list[Request]:
    approve = "/api/orders/{}/approve"
    return [
        Request("list", "GET", "/api/orders?first=25", 200),
        Request("list three", "GET", "/api/orders?first=3", 200),
        Request("list after three", "GET", f"/api/orders?first=3&after={cursor(3)}", 200),
        Request("approve", "POST", approve.format(1), 200),
        Request("approve again", "POST", approve.format(1), 200),  # public: no pending check at this rung
        Request("approve missing", "POST", approve.format(MISSING), 404),
    ]


def signed_in_requests(tokens: dict[str, str], organization: int | None) -> list[Request]:
    """Rung 3 (`organization` None: roles are app-wide) and rungs 4 and 5 (the caller acts in one)."""

    def headers(who: str, org: int | None = organization) -> dict[str, str]:
        out = {"Authorization": f"Bearer {tokens[who]}"}
        if org is not None:
            out["X-Organization"] = str(org)
        return out

    approve = "/api/orders/{}/approve"
    scoped = organization is not None
    requests = [
        Request("manager lists", "GET", "/api/orders?first=100", 200, headers("manager")),
        Request("clerk lists", "GET", "/api/orders?first=100", 200, headers("clerk")),
        Request("anonymous lists", "GET", "/api/orders", 403),
        Request("manager approves", "POST", approve.format(1), 200, headers("manager")),
        Request("manager approves again", "POST", approve.format(1), 403, headers("manager")),
        Request("clerk approves", "POST", approve.format(2), 403, headers("clerk")),
        Request("manager approves missing", "POST", approve.format(MISSING), 404, headers("manager")),
        Request("bad token approves", "POST", approve.format(3), 401, {**headers("manager"), "Authorization": "Bearer nope"}),
    ]
    if scoped:
        requests += [
            Request("clerk cannot see a big order", "POST", approve.format(BIG_ORDER), 404, headers("clerk")),
            Request("manager approves a big order", "POST", approve.format(BIG_ORDER), 200, headers("manager")),
            Request("other organization's order", "POST", approve.format(POOL_ORDER), 404, headers("manager")),
            Request("non-member approves", "POST", approve.format(POOL_ORDER), 403, headers("owner", common.APPROVE_ORG)),
            Request("owner approves", "POST", approve.format(4), 403, headers("owner")),
            Request("anonymous in an organization", "GET", "/api/orders", 401, {"X-Organization": "1"}),
            Request("signed in, no organization", "GET", "/api/orders", 403, {"Authorization": f"Bearer {tokens['manager']}"}),
            Request("bad organization header", "GET", "/api/orders", 422, headers("manager", None) | {"X-Organization": "abc"}),
        ]
    return requests


def requests_for(rung: int, tokens: dict[str, str]) -> list[Request]:
    if rung == 1:
        return quote_requests()
    if rung == 2:
        return open_requests()
    return signed_in_requests(tokens, None if rung == 3 else common.LIST_ORG)


Queued = tuple[int, int, int]
"""The arguments of one `notify_customer` job the FastAPI twin queued: order, user, organization."""

NEVER_CONNECTED = "redis://127.0.0.1:1/0"
"""The Celery app of the test is never connected: the twin queues through the recorder, and the
queued jobs run in process (`apply`)."""


@dataclass
class Ladder:
    rung: int
    url: str
    bast: Bast
    fastapi: ASGIApp
    queued: list[Queued]
    worker: Any  # the Celery app that runs the twin's jobs (rung 6)
    tokens: dict[str, str] = field(default_factory=lambda: {})

    async def reset(self) -> None:
        """Every order pending, no audit rows, the same users and organizations: a fresh start."""
        info = await seed(
            self.url, self.rung, app_key=APP_KEY, list_orders=LIST_ORDERS, approve_orders=APPROVE_ORDERS
        )
        self.tokens = {name.removesuffix("_token"): token for name, token in info.items() if name.endswith("_token")}
        common.EVENTS.reset()
        common.NOTIFIED.reset()
        self.queued.clear()

    async def run(self, app: ASGIApp, between: Callable[[], Awaitable[None]] | None = None) -> Outcome:
        """The rung's requests against `app`; then `between` (if given) and the queued jobs."""
        await self.reset()
        responses: list[tuple[int, Any]] = []
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for request in requests_for(self.rung, self.tokens):
                response = await client.request(request.method, request.path, headers=request.headers, json=request.json)
                body: Any = response.json()
                assert response.status_code == request.status, (request.name, response.status_code, body)
                responses.append((response.status_code, normalise(request, body)))
        if between is not None:
            await between()
        await self.run_jobs(app)
        return Outcome(responses, *await self.side_effects())

    async def run_jobs(self, app: ASGIApp) -> None:
        """Run every job `app` queued (rung 6): Bast's memory queue, or the twin's recorded calls."""
        if self.rung < 6:
            return
        if app is self.bast:
            await run_pending()
            return
        for args in self.queued:
            self.worker.tasks[celery_app.NOTIFY_TASK].apply(args=args)

    async def side_effects(self) -> tuple[list[Any], list[Any], tuple[int, list[int]], tuple[int, list[int]]]:
        """Orders that were approved or touched, the audit rows (without ids and timestamps), the
        events, and the customers notified."""
        events = (common.EVENTS.count, list(common.EVENTS.recent))
        notified = (common.NOTIFIED.count, list(common.NOTIFIED.recent))
        if self.rung < 2:
            return [], [], events, notified
        engine = create_async_engine(self.url)
        try:
            async with engine.connect() as conn:
                orders = [
                    tuple(row)
                    for row in await conn.execute(
                        text("SELECT id, status FROM orders WHERE status <> 'pending' OR updated_at <> created_at ORDER BY id")
                    )
                ]
                audit: list[Any] = []
                if self.rung >= 5:
                    rows = await conn.execute(
                        text(
                            "SELECT action, outcome, error, actor_type, actor_id, via, record_id, organization_id, inputs "
                            "FROM bast_audit_entries ORDER BY id"
                        )
                    )
                    audit = [(*row[:8], json.loads(row[8]) if isinstance(row[8], str) else row[8]) for row in rows]
        finally:
            await engine.dispose()
        return orders, audit, events, notified

    async def execute(self, sql: str, **params: Any) -> None:
        """One statement against the ladder's database, committed (to change things between the requests and the jobs)."""
        engine = create_async_engine(self.url)
        try:
            async with engine.begin() as conn:
                await conn.execute(text(sql), params)
        finally:
            await engine.dispose()


def normalise(request: Request, body: Any) -> Any:
    """An approve stamps `updated_at` with the time it ran: check it moved, then compare the rest."""
    if request.status == 200 and request.path.endswith("/approve"):
        assert body["updated_at"] != SEED_UPDATED, request.name
        body = {**body, "updated_at": "<now>"}
    return body


@pytest.fixture
async def ladder(rung: int, tmp_path: Path, fresh_process: None) -> AsyncIterator[Ladder]:
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/ladder.db"
    if rung >= 2 and make_url(url).get_backend_name() not in LADDER_DATABASES:
        pytest.skip("the benchmark ladder runs on Postgres (and SQLite for the default suite) only")
    settings = Settings(database_url=url if rung >= 2 else None, app_key=SecretStr(APP_KEY), queue_driver="memory")
    app = bast_app.create_app(rung, settings)
    queued: list[Queued] = []

    def enqueue(order_id: int, user_id: int, organization_id: int) -> None:
        queued.append((order_id, user_id, organization_id))

    twin = fastapi_app.create_app(
        rung,
        database_url=url if rung >= 2 else None,
        app_key=APP_KEY,
        redis_url=NEVER_CONNECTED if rung >= 6 else None,
        enqueue=enqueue if rung >= 6 else None,
    )
    worker = celery_app.make_celery(NEVER_CONNECTED, url) if rung >= 6 else None
    if rung < 2:
        yield Ladder(rung, url, app, twin, queued, worker)
        return
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield Ladder(rung, url, app, twin, queued, worker)
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        await twin.state.engine.dispose()
        if worker is not None:
            celery_app.dispose(worker)
        bast_db.reset()


@pytest.mark.parametrize("rung", common.RUNGS)
async def test_bast_and_fastapi_agree(rung: int, ladder: Ladder) -> None:
    bast = await ladder.run(ladder.bast)
    other = await ladder.run(ladder.fastapi)
    for request, b, f in zip(requests_for(rung, ladder.tokens), bast.responses, other.responses):
        assert b == f, request.name
    assert bast.orders == other.orders
    assert bast.audit == other.audit
    assert bast.events == other.events
    assert bast.notified == other.notified


def job_row(outcome: str, error: str | None, order_id: int) -> tuple[Any, ...]:
    """The audit row of one `notify_customer` attempt, as the manager in the list organization."""
    return (
        common.NOTIFY_ACTION, outcome, error, "user", str(common.MANAGER_ID), "job", order_id, common.LIST_ORG,
        {"order_id": order_id},
    )


@pytest.mark.parametrize("rung", [6])
async def test_rung_six_runs_one_job_per_approve(rung: int, ladder: Ladder) -> None:
    out = await ladder.run(ladder.fastapi)
    assert len(ladder.queued) == 2
    assert out.notified == (2, [1, BIG_ORDER])
    assert [row for row in out.audit if row[5] == "job"] == [job_row("succeeded", None, 1), job_row("succeeded", None, BIG_ORDER)]


REMOVE_MEMBERSHIP = "DELETE FROM memberships WHERE user_id = :user AND organization_id = :org"
DEMOTE_TO_CLERK = "UPDATE memberships SET role = 'clerk' WHERE user_id = :user AND organization_id = :org"
DEACTIVATE = "UPDATE users SET is_active = false WHERE id = :user"


@pytest.mark.parametrize(
    ("rung", "change", "rows"),
    [
        # the manager left the organization: the actor's lookup refuses them
        (6, REMOVE_MEMBERSHIP, [("denied", "CallerDenied", 1), ("denied", "CallerDenied", BIG_ORDER)]),
        # the account was deactivated: the actor's lookup refuses it first
        (6, DEACTIVATE, [("denied", "Unauthenticated", 1), ("denied", "Unauthenticated", BIG_ORDER)]),
        # now a clerk: the policy refuses the small order; the clerk scope hides the big one
        (6, DEMOTE_TO_CLERK, [("denied", "PolicyDenied", 1), ("failed", "NotFound", BIG_ORDER)]),
    ],
    ids=["membership removed", "account deactivated", "demoted to clerk"],
)
async def test_rung_six_job_refused_when_the_manager_changed(
    rung: int, change: str, rows: list[tuple[str, str, int]], ladder: Ladder
) -> None:
    async def change_the_manager() -> None:
        await ladder.execute(change, user=common.MANAGER_ID, org=common.LIST_ORG)

    bast = await ladder.run(ladder.bast, between=change_the_manager)
    assert bast.notified == (0, [])
    assert [row for row in bast.audit if row[5] == "job"] == [job_row(*row) for row in rows]
    other = await ladder.run(ladder.fastapi, between=change_the_manager)
    assert other.notified == (0, [])
    assert bast.audit == other.audit


@pytest.mark.parametrize("rung", [5])
async def test_rung_five_writes_audit_rows_and_events(rung: int, ladder: Ladder) -> None:
    out = await ladder.run(ladder.bast)
    assert [order_id for order_id, _ in out.orders] == [1, BIG_ORDER]
    assert Counter(row[1] for row in out.audit) == {"succeeded": 2, "denied": 5}
    assert out.events == (2, [1, BIG_ORDER])
    assert out.audit[0] == (
        "approve_order", "succeeded", None, "user", str(common.MANAGER_ID), "rest", 1, common.LIST_ORG, {"order_id": 1}
    )
    assert out.audit[3][:4] == ("approve_order", "denied", "Unauthenticated", "anonymous")


def test_the_redaction_is_bast_s() -> None:
    sample = {
        "order_id": 1,
        "Password": "x",
        "nested": {"api-key": "k", "note": "fine", "items": [{"session_id": "s", "sku": "a"}]},
        "authorization": "Bearer x",
    }
    assert fastapi_app.redact(sample) == redact(sample)
    assert fastapi_app.redact({"order_id": 7}) == {"order_id": 7}
