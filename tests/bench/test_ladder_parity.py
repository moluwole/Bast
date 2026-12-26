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

At rung 7 the requests are page views (`GET /orders` with a seeded session cookie, or none): the HTML is
compared whole (both apps render the same templates) and as what a reader sees (the signed-in user's
name, the table's rows, the next-page link), with the page's security headers, the redirect's location
and the cookie it clears.
"""

import json
import os
import re
from base64 import urlsafe_b64encode
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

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
JOB_RUNG = 6
"""The rung whose approve queues a job (rung 7 branches off rung 5: no jobs)."""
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
            Request("signed in, no organization, approves", "POST", approve.format(BIG_ORDER), 403, headers("manager", None)),
            Request("anonymous approves", "POST", approve.format(BIG_ORDER), 401),
            Request("bad organization header", "GET", "/api/orders", 422, headers("manager", None) | {"X-Organization": "abc"}),
        ]
    return requests


def session_cookie(session_id: str) -> dict[str, str]:
    return {"Cookie": f"{common.SESSION_COOKIE}={session_id}"}


def page_requests() -> list[Request]:
    """Rung 7: the orders page, signed in as the manager or the clerk (clerk scope), or not at all."""
    path, page_two = common.PAGE_PATH, f"{common.PAGE_PATH}?after={cursor(25)}"
    manager, clerk = session_cookie(common.MANAGER_SESSION), session_cookie(common.CLERK_SESSION)
    return [
        Request("manager views orders", "GET", path, 200, manager),
        Request("manager views page two", "GET", page_two, 200, manager),
        Request("clerk views orders", "GET", path, 200, clerk),
        Request("clerk views page two", "GET", page_two, 200, clerk),
        Request("anonymous views orders", "GET", path, 303),
        Request("anonymous views page two", "GET", page_two, 303),
        Request("unknown session", "GET", path, 303, session_cookie("u" * 43)),
        Request("malformed session", "GET", path, 303, session_cookie("nope")),
    ]


def requests_for(rung: int, tokens: dict[str, str]) -> list[Request]:
    if rung == 1:
        return quote_requests()
    if rung == 7:
        return page_requests()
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
                body: Any = response.json() if self.rung < 7 else seen(response)
                assert response.status_code == request.status, (request.name, response.status_code, body)
                responses.append((response.status_code, normalise(request, body)))
        if between is not None:
            await between()
        await self.run_jobs(app)
        return Outcome(responses, *await self.side_effects())

    async def run_jobs(self, app: ASGIApp) -> None:
        """Run every job `app` queued (rung 6 only): Bast's memory queue, or the twin's recorded calls."""
        if self.rung != JOB_RUNG:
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


PAGE_HEADERS = ("content-security-policy", "x-content-type-options", "x-frame-options", "referrer-policy", "cache-control")
ROW = re.compile(r"<tr><td>(.*?)</td><td>(.*?)</td><td>(.*?)</td><td>(.*?)</td></tr>")
USER = re.compile(r'<strong class="user">(.*?)</strong>')
NEXT = re.compile(r'<a rel="next" href="(.*?)">')


@dataclass(frozen=True)
class Seen:
    """A rung 7 response as a reader (and a browser) sees it, and its HTML (but for Bast's kept trailing newline:
    the two apps render the same templates to the same page)."""

    html: str
    user: str | None
    rows: list[tuple[str, ...]]
    next: str | None
    location: str | None
    set_cookie: list[str]
    headers: dict[str, str | None]


def seen(response: httpx.Response) -> Seen:
    html = response.text if response.headers.get("content-type", "").startswith("text/html") else ""
    user, link = USER.search(html), NEXT.search(html)
    return Seen(
        html=html.strip(),
        user=user.group(1) if user else None,
        rows=[tuple(row) for row in ROW.findall(html)],
        next=link.group(1) if link else None,
        location=response.headers.get("location"),
        set_cookie=response.headers.get_list("set-cookie"),
        headers={name: response.headers.get(name) for name in PAGE_HEADERS},
    )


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
        redis_url=NEVER_CONNECTED if rung == JOB_RUNG else None,
        enqueue=enqueue if rung == JOB_RUNG else None,
    )
    worker = celery_app.make_celery(NEVER_CONNECTED, url) if rung == JOB_RUNG else None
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
    assert Counter(row[1] for row in out.audit) == {"succeeded": 2, "denied": 6}
    assert out.events == (2, [1, BIG_ORDER])
    assert out.audit[0] == (
        "approve_order", "succeeded", None, "user", str(common.MANAGER_ID), "rest", 1, common.LIST_ORG, {"order_id": 1}
    )
    assert out.audit[3][:4] == ("approve_order", "denied", "Unauthenticated", "anonymous")


@pytest.mark.parametrize("rung", [7])
async def test_rung_seven_page_shows_the_organization_s_orders(rung: int, ladder: Ladder) -> None:
    out = await ladder.run(ladder.bast)
    manager, manager_two, clerk, clerk_two, anonymous, anonymous_two, unknown, malformed = (
        body for _, body in out.responses
    )
    assert manager.user == "Manager" and clerk.user == "Clerk"
    assert [row[0] for row in manager.rows] == [str(n) for n in range(1, 26)]
    assert manager.rows[0] == ("1", "1", "11.50", "pending")
    assert manager.next == f"/orders?after={cursor(25)}"
    assert [row[0] for row in manager_two.rows] == [str(n) for n in range(26, BIG_ORDER + 1)]
    assert [row[0] for row in clerk_two.rows] == [str(n) for n in range(26, BIG_ORDER)]  # the clerk scope hides the big one
    assert manager_two.next is None and clerk_two.next is None
    assert manager.headers == {
        "content-security-policy": common.PAGE_CSP,
        "x-content-type-options": "nosniff",
        "x-frame-options": "DENY",
        "referrer-policy": "same-origin",
        "cache-control": "no-store",
    }
    assert anonymous.location == "/sign-in?next=%2Forders"
    assert anonymous_two.location == f"/sign-in?next={quote(f'/orders?after={cursor(25)}', safe='')}"
    assert anonymous.set_cookie == [] and anonymous.headers["cache-control"] is None
    for ended in (unknown, malformed):
        assert ended.location == "/sign-in?next=%2Forders"
        assert ended.set_cookie == [fastapi_app.CLEAR_SESSION_COOKIE]
        assert ended.headers["cache-control"] == "no-store"
    assert out.audit == []  # a successful list is not audited, and an anonymous visitor's refusal neither


async def page_status(app: ASGIApp, session_id: str) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(common.PAGE_PATH, headers=session_cookie(session_id))


async def session_rows(ladder: Ladder) -> dict[int, Any]:
    """Each seeded session's last-seen time, by user (a deleted session is missing)."""
    engine = create_async_engine(ladder.url)
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(text("SELECT user_id, last_seen_at FROM browser_sessions"))
            return {row[0]: row[1] for row in rows}
    finally:
        await engine.dispose()


ENDED = {
    "signed out everywhere": "UPDATE users SET session_generation = 1 WHERE id = :user",
    "deactivated": "UPDATE users SET is_active = false WHERE id = :user",
    "expired": "UPDATE browser_sessions SET expires_at = :past WHERE user_id = :user",
    "idle": "UPDATE browser_sessions SET last_seen_at = :past WHERE user_id = :user",
}


@pytest.mark.parametrize("rung", [7])
@pytest.mark.parametrize("change", sorted(ENDED))
async def test_rung_seven_ended_session_signs_out_in_both_apps(rung: int, change: str, ladder: Ladder) -> None:
    past = datetime.now(UTC) - timedelta(days=1)
    for app in (ladder.bast, ladder.fastapi):
        await ladder.reset()
        await ladder.execute(ENDED[change], user=common.MANAGER_ID, past=past_value(ladder, past))
        response = await page_status(app, common.MANAGER_SESSION)
        assert response.status_code == 303, (app, response.text)
        assert response.headers["location"] == "/sign-in?next=%2Forders"
        assert response.headers.get_list("set-cookie") == [fastapi_app.CLEAR_SESSION_COOKIE]
        assert list(await session_rows(ladder)) == [common.CLERK_ID]  # the ended session is deleted


@pytest.mark.parametrize("rung", [7])
async def test_rung_seven_writes_last_seen_at_most_once_a_minute(rung: int, ladder: Ladder) -> None:
    stale = datetime.now(UTC) - timedelta(seconds=common.SESSION_TOUCH_EVERY + 5)
    for app in (ladder.bast, ladder.fastapi):
        await ladder.reset()
        fresh = await session_rows(ladder)
        await ladder.execute(
            "UPDATE browser_sessions SET last_seen_at = :stale WHERE user_id = :user",
            stale=past_value(ladder, stale),
            user=common.CLERK_ID,
        )
        assert (await page_status(app, common.MANAGER_SESSION)).status_code == 200
        assert (await page_status(app, common.CLERK_SESSION)).status_code == 200
        after = await session_rows(ladder)
        assert after[common.MANAGER_ID] == fresh[common.MANAGER_ID], app  # seen moments ago: not written
        assert as_utc(after[common.CLERK_ID]) > stale + timedelta(seconds=30), app  # stale: written now


@pytest.mark.parametrize("rung", [7])
async def test_rung_seven_member_no_more_is_refused_in_both_apps(rung: int, ladder: Ladder) -> None:
    for app in (ladder.bast, ladder.fastapi):
        await ladder.reset()
        await ladder.execute(REMOVE_MEMBERSHIP, user=common.MANAGER_ID, org=common.LIST_ORG)
        response = await page_status(app, common.MANAGER_SESSION)
        assert response.status_code == 403, app
        assert response.headers["cache-control"] == "no-store"


def past_value(ladder: Ladder, moment: datetime) -> datetime | str:
    """`moment` as the seed binds a timestamp: a datetime on Postgres, text on SQLite."""
    if make_url(ladder.url).get_backend_name() == "postgresql":
        return moment
    return moment.strftime("%Y-%m-%d %H:%M:%S.%f")


def as_utc(value: Any) -> datetime:
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def test_rung_seven_constants_are_bast_s() -> None:
    """The twin's copies of Bast's cookie, timing and header values (it must not import Bast)."""
    from bast.settings import DEFAULT_CSP
    from bast.views import cookies

    defaults = Settings.model_fields
    assert common.SESSION_COOKIE == cookies.SESSION_COOKIE
    assert common.SESSION_TOUCH_EVERY == cookies.TOUCH_EVERY
    assert common.SESSION_IDLE_TIMEOUT == defaults["session_idle_timeout"].default
    assert common.SIGN_IN_PATH == defaults["sign_in_path"].default
    assert common.PAGE_CSP == DEFAULT_CSP
    assert common.session_hash(common.MANAGER_SESSION) == cookies.hash_id(common.MANAGER_SESSION)
    for value in (common.MANAGER_SESSION, common.CLERK_SESSION, common.SESSION_CSRF_SECRET):
        assert cookies.is_secret_shape(value) and common.SESSION_ID_SHAPE.fullmatch(value)
    assert fastapi_app.CLEAR_SESSION_COOKIE == cookies.cookie_header(cookies.SESSION_COOKIE, "", secure=True, clear=True)


def test_the_redaction_is_bast_s() -> None:
    sample = {
        "order_id": 1,
        "Password": "x",
        "nested": {"api-key": "k", "note": "fine", "items": [{"session_id": "s", "sku": "a"}]},
        "authorization": "Bearer x",
    }
    assert fastapi_app.redact(sample) == redact(sample)
    assert fastapi_app.redact({"order_id": 7}) == {"order_id": 7}
