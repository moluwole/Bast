"""The scheduler: every fire of every entry is queued at most once, even with several schedulers running;
a fire left unqueued is retried, and one entry never holds up another."""

import asyncio
import logging
import re
import secrets
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from bast._context import context
from bast.auth import issue_access_token
from bast.jobs.envelope import ActorRef, Envelope, JobStatus
from bast.jobs.job import Queued
from bast.jobs.scheduler import CLAIM_TTL, MAX_CATCH_UP_MINUTES, run_due, serve
from bast.jobs.schedule import Schedule
from bast.jobs.runtime import runtime
from bast.organizations import Membership, Organization
from tests.jobs.conftest import SYSTEM, Build, Clock, both_drivers, driver, make_user, queued, shop

ORGS = ("database", "auth", "organizations", "audit", "jobs")
SECRET_INPUT = "the-secret-input-value"


def epoch(*args: int) -> float:
    return datetime(*args, tzinfo=UTC).timestamp()


def entry(name: str = "nightly", cron: str = "0 3 * * *", **kw: object) -> Schedule:
    return Schedule(name, shop().ScheduledTick, cron, **kw)  # pyright: ignore[reportArgumentType]


def test_the_limits_are_as_specified() -> None:
    # A claim outlives the catch-up window (60 minutes) plus two hours of clock skew between schedulers.
    assert (MAX_CATCH_UP_MINUTES, CLAIM_TTL) == (60, 10_800)


@both_drivers
async def test_queues_due_entry_as_schedule_actor(build: Build) -> None:
    await build()
    ids = await run_due([entry()], since=epoch(2026, 12, 7, 2, 59, 30), until=epoch(2026, 12, 7, 3, 0, 30))
    assert len(ids) == 1
    status = await driver().get_status(ids[0])
    assert status is not None
    assert status.name == "scheduled_tick"
    assert status.queued_by == ActorRef(type="system", id="schedule:nightly", organization_id=None)
    assert status.organization_id is None
    assert [e.job_id for e in await queued()] == ids


@both_drivers
async def test_nothing_due_queues_nothing(build: Build) -> None:
    await build()
    assert await run_due([entry()], since=epoch(2026, 12, 7, 3, 0, 30), until=epoch(2026, 12, 7, 3, 5)) == []


@both_drivers
async def test_two_schedulers_queue_once(build: Build) -> None:
    await build()
    window = {"since": epoch(2026, 12, 7, 2, 59, 30), "until": epoch(2026, 12, 7, 3, 0, 30)}
    first = await run_due([entry()], **window)
    second = await run_due([entry()], **window)
    assert (len(first), second) == (1, [])
    assert len(await queued()) == 1


@both_drivers
async def test_claim_key_is_the_name_and_utc_minute(build: Build) -> None:
    await build()
    await run_due([entry()], since=epoch(2026, 12, 7, 2, 59, 30), until=epoch(2026, 12, 7, 3, 0, 30))
    assert not await driver().claim("schedule:nightly@2026-12-07T03:00Z", ttl=10)
    assert await driver().claim("schedule:nightly@2026-12-07T03:01Z", ttl=10)


@both_drivers
async def test_catches_up_within_limit(build: Build) -> None:
    await build()
    until = epoch(2026, 12, 7, 12, 40)
    ids = await run_due([entry(cron="*/10 * * * *")], since=until - 40 * 60, until=until)
    assert len(ids) == 4


@both_drivers
async def test_does_not_backfill_past_limit(build: Build) -> None:
    await build()
    until = epoch(2026, 12, 7, 12, 40)
    ids = await run_due([entry(cron="*/10 * * * *")], since=until - 3 * 3600, until=until)
    assert len(ids) == 6  # 11:50 (exclusive start 11:40) .. 12:40


@both_drivers
async def test_dst_repeated_hour_fires_once(build: Build) -> None:
    await build()
    # Europe/London 2027-10-31: 01:30 happens at 00:30Z and again at 01:30Z
    # (the catch-up limit is an hour, so the two hours are two passes, as a running scheduler sees them)
    london = [entry(cron="30 1 * * *", timezone="Europe/London")]
    first = await run_due(london, since=epoch(2027, 10, 31, 0, 0) - 1, until=epoch(2027, 10, 31, 1, 0))
    second = await run_due(london, since=epoch(2027, 10, 31, 1, 0), until=epoch(2027, 10, 31, 2, 0))
    assert (len(first), second) == (1, [])


@both_drivers
async def test_named_organization(build: Build) -> None:
    await build(ORGS)
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="A", slug="a")
        await org.save()
    [job_id] = await run_due(
        [entry(organization=org.id)], since=epoch(2026, 12, 7, 2, 59), until=epoch(2026, 12, 7, 3, 0)
    )
    [envelope] = await queued()
    assert (envelope.job_id, envelope.organization_id) == (job_id, org.id)
    assert envelope.actor == ActorRef(type="system", id="schedule:nightly", organization_id=org.id)


@both_drivers
async def test_per_organization_queues_one_each(build: Build) -> None:
    await build(ORGS)
    window = {"since": epoch(2026, 12, 7, 2, 59), "until": epoch(2026, 12, 7, 3, 0)}
    assert await run_due([entry(per_organization=True)], **window) == []  # no organizations
    async with context(actor=SYSTEM, org=None):
        a, b = Organization(name="A", slug="a"), Organization(name="B", slug="b")
        await a.save()
        await b.save()
    ids = await run_due([entry(per_organization=True)], **window)
    assert len(ids) == 2
    assert sorted(e.organization_id or 0 for e in await queued()) == sorted([a.id, b.id])
    assert await run_due([entry(per_organization=True)], **window) == []  # each already claimed
    assert not await driver().claim(f"schedule:nightly@2026-12-07T03:00Z#{a.id}", ttl=10)


@both_drivers
async def test_queue_failure_releases_claim_and_continues(
    build: Build, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await build()
    from bast.jobs import scheduler

    real = scheduler.queue_as

    async def flaky(job: type, inputs: dict[str, object], ref: ActorRef, **kw: object) -> Queued:  # pyright: ignore[reportMissingTypeArgument,reportUnknownParameterType]
        if ref.id == "schedule:first":  # the entries run concurrently: fail by name, not by call order
            raise ConnectionError("redis://:hunter2@cache.internal:6379 refused")
        return await real(job, inputs, ref, **kw)  # pyright: ignore[reportUnknownArgumentType,reportArgumentType]

    monkeypatch.setattr(scheduler, "queue_as", flaky)
    entries = [
        entry("first", inputs={"label": SECRET_INPUT}),
        entry("second", inputs={"label": "ok"}),
    ]
    with caplog.at_level(logging.DEBUG, logger="bast.jobs"):
        ids = await run_due(entries, since=epoch(2026, 12, 7, 2, 59), until=epoch(2026, 12, 7, 3, 0))
    assert len(ids) == 1
    [envelope] = await queued()
    assert envelope.actor.id == "schedule:second"
    assert await driver().claim("schedule:first@2026-12-07T03:00Z", ttl=10)  # released
    text = caplog.text
    assert "first" in text and "ConnectionError" in text
    assert SECRET_INPUT not in text and "hunter2" not in text and "refused" not in text
    assert all(r.exc_info is None for r in caplog.records if r.name == "bast.jobs")


async def test_scheduled_status_readable_only_by_jobs_view(build: Build) -> None:
    app = await build(ORGS)
    async with context(actor=SYSTEM, org=None):
        a, b = Organization(name="A", slug="a"), Organization(name="B", slug="b")
        await a.save()
        await b.save()
    admin = await make_user("admin@x.io", roles=())
    member = await make_user("member@x.io", roles=())
    other = await make_user("other@x.io", roles=())
    async with context(actor=SYSTEM, org=None):
        await Membership(user_id=int(admin.id or 0), organization_id=a.id, role="admin").save()
        await Membership(user_id=int(member.id or 0), organization_id=a.id, role="member").save()
        await Membership(user_id=int(other.id or 0), organization_id=b.id, role="admin").save()
    [job_id] = await run_due(
        [entry(organization=a.id)], since=epoch(2026, 12, 7, 2, 59), until=epoch(2026, 12, 7, 3, 0)
    )

    async def read(user: object, org: int) -> int:
        actor = user  # an Actor
        token = issue_access_token(int(actor.id or 0))  # pyright: ignore[reportAttributeAccessIssue,reportUnknownMemberType,reportUnknownArgumentType]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:  # pyright: ignore[reportArgumentType]
            response = await client.post(
                "/api/jobs/status",
                json={"job_id": job_id},
                headers={"Authorization": f"Bearer {token}", "X-Organization": str(org)},
            )
        return response.status_code

    assert await read(admin, a.id) == 200
    assert await read(member, a.id) == 404
    assert await read(other, b.id) == 404


async def test_serve_stops_on_event(build: Build, clock: Clock) -> None:
    await build()
    stop = asyncio.Event()
    stop.set()
    await asyncio.wait_for(serve(stop=stop), timeout=2)


async def test_serve_queues_the_current_minute_reports_and_stops_during_sleep(build: Build, clock: Clock) -> None:
    await build()
    clock.now = epoch(2026, 12, 7, 3, 0, 20)
    runtime().schedule = (entry(cron="* * * * *"),)
    stop = asyncio.Event()
    reports: list[str] = []
    task = asyncio.create_task(serve(stop=stop, report=reports.append))
    for _ in range(100):
        if reports:
            break
        await asyncio.sleep(0.02)
    stop.set()
    await asyncio.wait_for(task, timeout=2)  # the sleep ends at once
    [envelope] = await queued()
    assert len(reports) == 1 and "nightly" in reports[0] and envelope.job_id in reports[0]


async def test_serve_survives_a_failing_pass(
    build: Build, clock: Clock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await build()
    from bast.jobs import scheduler

    async def boom(*args: object, **kwargs: object) -> list[tuple[str, str]]:
        raise ConnectionError("redis://:hunter2@cache:6379 down")

    monkeypatch.setattr(scheduler, "_due", boom)
    stop = asyncio.Event()
    with caplog.at_level(logging.DEBUG, logger="bast.jobs"):
        task = asyncio.create_task(serve(stop=stop))
        await asyncio.sleep(0.1)
        assert not task.done()
        stop.set()
        await asyncio.wait_for(task, timeout=2)
    assert "ConnectionError" in caplog.text and "hunter2" not in caplog.text


async def make_organizations(count: int) -> list[int]:
    """`count` organizations, inserted in one statement; their ids, in order."""
    from sqlalchemy import insert, select

    table = Organization.__table__
    async with context(actor=SYSTEM, org=None) as ctx:
        rows = [{"name": f"Org {n}", "slug": f"org-{n}"} for n in range(count)]
        await ctx.session.execute(insert(table), rows)
        return list((await ctx.session.execute(select(table.c.id).order_by(table.c.id))).scalars())


async def test_a_failed_organization_read_skips_only_that_entry(
    build: Build, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await build(ORGS)
    from bast.jobs import scheduler

    async def down(*args: object, **kwargs: object) -> list[int]:
        raise ConnectionError("postgresql://app:hunter2@db.internal/app refused")

    monkeypatch.setattr(scheduler, "_organization_page", down)
    with caplog.at_level(logging.DEBUG, logger="bast.jobs"):
        ids = await run_due(
            [entry("each", per_organization=True), entry("plain")],
            since=epoch(2026, 12, 7, 2, 59),
            until=epoch(2026, 12, 7, 3, 0),
        )
    [envelope] = await queued()
    assert ids == [envelope.job_id] and envelope.actor.id == "schedule:plain"
    assert "schedule entry 'each': skipped this pass (ConnectionError)" in caplog.text
    assert "hunter2" not in caplog.text


@both_drivers
async def test_a_failed_claim_skips_only_that_entry(
    build: Build, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await build()
    queue = driver()
    real = queue.claim

    async def claim(key: str, *, ttl: float) -> bool:
        if key.startswith("schedule:broken@"):
            raise ConnectionError("redis://:hunter2@cache:6379 down")
        return await real(key, ttl=ttl)

    monkeypatch.setattr(queue, "claim", claim)
    with caplog.at_level(logging.DEBUG, logger="bast.jobs"):
        ids = await run_due(
            [entry("broken"), entry("fine")], since=epoch(2026, 12, 7, 2, 59), until=epoch(2026, 12, 7, 3, 0)
        )
    [envelope] = await queued()
    assert ids == [envelope.job_id] and envelope.actor.id == "schedule:fine"
    assert "schedule entry 'broken': skipped this pass (ConnectionError)" in caplog.text
    assert "hunter2" not in caplog.text


async def test_a_slow_entry_does_not_delay_the_others_and_jobs_are_reported_as_queued(
    build: Build, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    await build()
    from bast.jobs import scheduler

    real = scheduler.queue_as
    release = asyncio.Event()

    async def slow_for_first(job: type, inputs: dict[str, object], ref: ActorRef, **kw: object) -> Queued:  # pyright: ignore[reportMissingTypeArgument,reportUnknownParameterType]
        if ref.id == "schedule:slow":
            await release.wait()
        return await real(job, inputs, ref, **kw)  # pyright: ignore[reportUnknownArgumentType,reportArgumentType]

    monkeypatch.setattr(scheduler, "queue_as", slow_for_first)
    clock.now = epoch(2026, 12, 7, 3, 0, 20)
    runtime().schedule = (entry("slow", cron="* * * * *"), entry("quick", cron="* * * * *"))
    stop = asyncio.Event()
    reports: list[str] = []
    task = asyncio.create_task(serve(stop=stop, report=reports.append))
    try:
        for _ in range(100):
            if reports:
                break
            await asyncio.sleep(0.02)
        assert len(reports) == 1 and "quick" in reports[0]  # while "slow" is still queuing
    finally:
        release.set()
        stop.set()
        await asyncio.wait_for(task, timeout=2)
    assert sorted(report.split()[1] for report in reports) == ["quick", "slow"]


async def test_organization_ids_are_read_as_ids_only_in_pages(build: Build, monkeypatch: pytest.MonkeyPatch) -> None:
    app = await build(ORGS)
    from sqlalchemy import event

    from bast.jobs import scheduler

    org_ids = await make_organizations(5)
    monkeypatch.setattr(scheduler, "ORGANIZATION_PAGE", 2)
    statements: list[str] = []

    def seen(conn: object, cursor: object, statement: str, *args: object) -> None:
        if "organizations" in statement.lower():
            statements.append(" ".join(statement.split()).lower())

    engine = app.database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", seen)
    try:
        ids = await run_due(
            [entry(per_organization=True)], since=epoch(2026, 12, 7, 2, 59), until=epoch(2026, 12, 7, 3, 0)
        )
    finally:
        event.remove(engine, "before_cursor_execute", seen)
    assert len(ids) == 5
    assert sorted(e.organization_id or 0 for e in await queued()) == org_ids
    assert len(statements) == 3  # 2 + 2 + 1
    mssql = app.database.engine.dialect.name == "mssql"
    for statement in statements:
        # The page size: SQL Server's TOP n, LIMIT n everywhere else.
        selected = statement.split(" from ")[0]
        if mssql:
            assert selected.startswith("select top "), statement
            selected = re.sub(r"^select top \S+ ", "select ", selected)
        else:
            assert " limit " in statement, statement
        assert selected == "select organizations.id", statement


async def test_per_organization_fires_are_queued_concurrently_up_to_the_limit(
    build: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    await build(ORGS)
    from bast.jobs import scheduler

    await make_organizations(100)
    real = scheduler.queue_as
    running = 0
    most = 0

    async def counting(job: type, inputs: dict[str, object], ref: ActorRef, **kw: object) -> Queued:  # pyright: ignore[reportMissingTypeArgument,reportUnknownParameterType]
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.005)
        running -= 1
        return await real(job, inputs, ref, **kw)  # pyright: ignore[reportUnknownArgumentType,reportArgumentType]

    monkeypatch.setattr(scheduler, "queue_as", counting)
    ids = await run_due(
        [entry(per_organization=True)], since=epoch(2026, 12, 7, 2, 59), until=epoch(2026, 12, 7, 3, 0)
    )
    assert len(ids) == 100
    assert most == scheduler.FANOUT_CONCURRENCY == 32


async def test_fires_dropped_by_the_catch_up_limit_are_logged(build: Build, caplog: pytest.LogCaptureFixture) -> None:
    await build()
    until = epoch(2026, 12, 7, 12, 40)
    with caplog.at_level(logging.DEBUG, logger="bast.jobs"):
        ids = await run_due(
            [entry(cron="*/10 * * * *", inputs={"label": SECRET_INPUT})], since=until - 3 * 3600, until=until
        )
    assert len(ids) == 6
    # Only the scheduler's warnings: a driver may log its own (asyncmy on MariaDB warns about named primary
    # keys), and the app's start-up warns on PostgreSQL and SQL Server while DATABASE_LOCK_TIMEOUT is unset.
    [record] = [r for r in caplog.records if r.levelno == logging.WARNING and r.name.startswith("bast.jobs")]
    assert record.getMessage() == "schedule entry 'nightly': 12 fires older than the 60-minute catch-up were dropped"
    assert SECRET_INPUT not in caplog.text


async def test_many_organizations_on_a_slow_queue_stay_within_the_pass_budget(
    build: Build, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Each claim takes 0.1 s of the pass's clock, on a 5 s budget: the first two batches of 32 fit
    (6.4 s is reached only once the second batch is done), so exactly 64 organizations are queued
    beside the plain entry. The clock is the pass's own, not the wall's, so a slow machine cannot
    make the organization read time out or the count vary; the read still has 5 real seconds."""
    await build(ORGS)
    from bast.jobs import scheduler

    org_ids = await make_organizations(2_000)
    queue = driver()
    real = queue.claim
    now = 0.0

    async def slow_claim(key: str, *, ttl: float) -> bool:
        nonlocal now
        now += 0.1
        return await real(key, ttl=ttl)

    monkeypatch.setattr(queue, "claim", slow_claim)
    monkeypatch.setattr(scheduler, "time", SimpleNamespace(monotonic=lambda: now))
    entries = [entry("each", per_organization=True), entry("plain")]
    window = {"since": epoch(2026, 12, 7, 2, 59), "until": epoch(2026, 12, 7, 3, 0)}
    with caplog.at_level(logging.DEBUG, logger="bast.jobs"):
        first = await run_due(entries, **window, budget=5.0)
    plain = [e for e in await queued() if e.actor.id == "schedule:plain"]
    assert len(plain) == 1 and plain[0].job_id in first  # queued on time, beside the slow fan-out
    assert len(first) == 1 + 64
    assert "schedule entry 'each': out of time this pass after 64 runs; the next pass continues" in caplog.text
    second = await run_due(entries, **window)  # the next pass finishes it, without repeats
    each = sorted(e.organization_id or 0 for e in await queued() if e.actor.id == "schedule:each")
    assert each == org_ids and len(first) + len(second) == 2_001


async def wait_until(condition: Callable[[], bool], timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, "timed out waiting"
        await asyncio.sleep(0.01)


async def test_serve_retries_a_fire_whose_queue_failed(
    build: Build, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    await build()
    from bast.jobs import scheduler

    real = scheduler.queue_as
    failures = 1
    calls: list[str] = []

    async def flaky_for_b(job: type, inputs: dict[str, object], ref: ActorRef, **kw: object) -> Queued:  # pyright: ignore[reportMissingTypeArgument,reportUnknownParameterType]
        nonlocal failures
        calls.append(str(ref.id))
        if ref.id == "schedule:b" and failures:
            failures -= 1
            raise ConnectionError("down")
        return await real(job, inputs, ref, **kw)  # pyright: ignore[reportUnknownArgumentType,reportArgumentType]

    monkeypatch.setattr(scheduler, "queue_as", flaky_for_b)
    # The clock stands still near the end of 03:00: serve wakes every 0.1s (real) but must not run
    # another pass until the clock's minute moves.
    clock.now = epoch(2026, 12, 7, 3, 0, 59) + 0.9
    runtime().schedule = (entry("a"), entry("b"))  # 03:00 daily
    stop = asyncio.Event()
    reports: list[str] = []
    task = asyncio.create_task(serve(stop=stop, report=reports.append))
    try:
        await wait_until(lambda: len(reports) == 1)
        assert " a " in reports[0]
        await asyncio.sleep(0.35)  # several wake-ups, same minute
        assert calls.count("schedule:b") == 1 and len(reports) == 1  # no retry before the minute moves
        clock.now = epoch(2026, 12, 7, 3, 1, 59) + 0.9  # the minute moves: B's 03:00 fire is retried
        await wait_until(lambda: len(reports) == 2)
        await asyncio.sleep(0.35)
        assert calls.count("schedule:b") == 2 and len(reports) == 2  # exactly one retry
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=2)
    assert sorted(str(e.actor.id) for e in await queued()) == ["schedule:a", "schedule:b"]
    assert " b " in reports[1]


async def test_serve_keeps_each_entrys_window_apart(
    build: Build, clock: Clock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await build()
    from bast.jobs import scheduler

    real = scheduler.queue_as

    async def b_is_down(job: type, inputs: dict[str, object], ref: ActorRef, **kw: object) -> Queued:  # pyright: ignore[reportMissingTypeArgument,reportUnknownParameterType]
        if ref.id == "schedule:b":
            raise ConnectionError("down")
        return await real(job, inputs, ref, **kw)  # pyright: ignore[reportUnknownArgumentType,reportArgumentType]

    monkeypatch.setattr(scheduler, "queue_as", b_is_down)
    clock.now = epoch(2026, 12, 7, 3, 0, 59) + 0.9
    runtime().schedule = (entry("a"), entry("b"))  # 03:00 daily
    stop = asyncio.Event()
    reports: list[str] = []
    with caplog.at_level(logging.DEBUG, logger="bast.jobs"):
        task = asyncio.create_task(serve(stop=stop, report=reports.append))
        try:
            for _ in range(100):
                if reports:
                    break
                await asyncio.sleep(0.01)
            clock.now = epoch(2026, 12, 7, 4, 1, 59) + 0.9  # past the catch-up limit for B's 03:00 fire
            for _ in range(100):
                if "dropped" in caplog.text:
                    break
                await asyncio.sleep(0.01)
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=2)
    dropped = [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()]
    # B's failed 03:00 fire is given up; A's 03:00 fire was queued, so A dropped nothing.
    assert dropped == ["schedule entry 'b': 1 fires older than the 60-minute catch-up were dropped"]
    assert [str(e.actor.id) for e in await queued()] == ["schedule:a"]


async def test_the_dropped_count_counts_only_fires_never_queued(
    build: Build, clock: Clock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """B's 03:00 fire always fails; its 03:01 .. 03:30 fires are queued while the window waits on
    03:00. When 03:00 falls past the catch-up limit, only it was never queued: one fire dropped."""
    await build()
    from bast.jobs import scheduler

    queue = driver()
    real_claim, real_queue = queue.claim, scheduler.queue_as
    claimed: list[str] = []

    async def claim(key: str, *, ttl: float) -> bool:
        claimed.append(key)
        return await real_claim(key, ttl=ttl)

    async def fails_at_three(job: type, inputs: dict[str, object], ref: ActorRef, **kw: object) -> Queued:  # pyright: ignore[reportMissingTypeArgument,reportUnknownParameterType]
        if claimed[-1].endswith("T03:00Z"):  # one entry, fires in order: the last claim is this fire's
            raise ConnectionError("down")
        return await real_queue(job, inputs, ref, **kw)  # pyright: ignore[reportUnknownArgumentType,reportArgumentType]

    monkeypatch.setattr(queue, "claim", claim)
    monkeypatch.setattr(scheduler, "queue_as", fails_at_three)
    clock.now = epoch(2026, 12, 7, 3, 0, 59) + 0.9
    runtime().schedule = (entry("b", cron="* * * * *"),)
    stop = asyncio.Event()
    reports: list[str] = []
    with caplog.at_level(logging.DEBUG, logger="bast.jobs"):
        task = asyncio.create_task(serve(stop=stop, report=reports.append))
        try:
            await wait_until(lambda: "not queued" in caplog.text)
            clock.now = epoch(2026, 12, 7, 3, 30, 59) + 0.9
            await wait_until(lambda: len(reports) == 30)  # 03:01 .. 03:30
            clock.now = epoch(2026, 12, 7, 4, 5, 59) + 0.9  # 03:00 .. 03:05 are past the catch-up limit
            await wait_until(lambda: "dropped" in caplog.text)
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=2)
    dropped = [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()]
    assert dropped == ["schedule entry 'b': 1 fires older than the 60-minute catch-up were dropped"]


async def test_out_of_time_counts_the_runs_it_reached(
    build: Build, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await build(ORGS)
    from bast.jobs import scheduler

    await make_organizations(3)
    monkeypatch.setattr(scheduler, "FANOUT_CONCURRENCY", 1)
    checks = 0

    def out_of_time(self: object) -> bool:
        nonlocal checks
        checks += 1
        return checks > 5  # one check before the page, then one per run: out of time after four runs

    monkeypatch.setattr(scheduler._Pass, "out_of_time", out_of_time)  # pyright: ignore[reportPrivateUsage]
    with caplog.at_level(logging.DEBUG, logger="bast.jobs"):
        ids = await run_due(
            [entry(cron="* * * * *", per_organization=True)],
            since=epoch(2026, 12, 7, 2, 58),
            until=epoch(2026, 12, 7, 3, 0),
        )
    assert len(ids) == 4
    assert (
        "schedule entry 'nightly': out of time this pass after 4 runs; the next pass continues" in caplog.text
    ), caplog.text


async def test_a_hung_organization_read_skips_only_that_entry_and_keeps_the_cadence(
    build: Build, clock: Clock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await build(ORGS)
    from bast.jobs import scheduler

    reads = 0

    async def hang(*args: object, **kwargs: object) -> list[int]:
        nonlocal reads
        reads += 1
        await asyncio.Event().wait()  # never answers
        return []

    monkeypatch.setattr(scheduler, "_organization_page", hang)
    monkeypatch.setattr(scheduler, "PASS_BUDGET", 0.2)
    clock.now = epoch(2026, 12, 7, 3, 0, 59) + 0.9
    runtime().schedule = (entry("each", cron="* * * * *", per_organization=True), entry("plain", cron="* * * * *"))
    stop = asyncio.Event()
    reports: list[str] = []
    with caplog.at_level(logging.DEBUG, logger="bast.jobs"):
        task = asyncio.create_task(serve(stop=stop, report=reports.append))
        try:
            await wait_until(lambda: "TimeoutError" in caplog.text)
            assert len(reports) == 1 and "plain" in reports[0]  # queued in the same pass
            clock.now = epoch(2026, 12, 7, 3, 1, 59) + 0.9  # the next minute's pass runs
            await wait_until(lambda: reads == 2 and len(reports) == 2)
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=2)
    assert "schedule entry 'each': skipped this pass (TimeoutError)" in caplog.text


@both_drivers
async def test_a_queue_that_timed_out_after_writing_never_queues_the_fire_twice(
    build: Build, clock: Clock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await build()
    queue = driver()
    real = queue.push
    pushed: list[tuple[str, bool]] = []

    async def wrote_then_timed_out(envelope: Envelope, *, status: JobStatus | None = None) -> bool:
        stored = await real(envelope, status=status)
        pushed.append((envelope.job_id, stored))
        if len(pushed) == 1:
            raise TimeoutError  # the job was written; the reply never came
        return stored

    monkeypatch.setattr(queue, "push", wrote_then_timed_out)
    clock.now = epoch(2026, 12, 7, 3, 0, 59) + 0.9
    runtime().schedule = (entry(),)
    stop = asyncio.Event()
    reports: list[str] = []
    with caplog.at_level(logging.DEBUG, logger="bast.jobs"):
        task = asyncio.create_task(serve(stop=stop, report=reports.append))
        try:
            await wait_until(lambda: len(pushed) == 1)
            clock.now = epoch(2026, 12, 7, 3, 1, 59) + 0.9  # the next pass tries the fire again
            await wait_until(lambda: len(reports) == 1)
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=2)
    [(job_id, stored), (again, stored_again)] = pushed
    assert (again, stored, stored_again) == (job_id, True, False)  # the same id; the second push stored nothing
    assert reports == [f"already queued nightly as job {job_id}"]
    assert f"schedule entry 'nightly': already queued as job {job_id}" in caplog.text
    assert [e.job_id for e in await queued()] == [job_id]  # queued once


async def test_a_scheduled_job_id_is_derived_from_its_fire(build: Build) -> None:
    await build()
    from bast.jobs import scheduler

    first = scheduler.job_id_for("schedule:nightly@2026-12-07T03:00Z")
    assert first == scheduler.job_id_for("schedule:nightly@2026-12-07T03:00Z")
    assert first != scheduler.job_id_for("schedule:nightly@2026-12-08T03:00Z")
    assert len(first) == len(secrets.token_urlsafe(16)) == 22
    assert re.fullmatch(r"[A-Za-z0-9_-]{22}", first)


async def test_without_app_key_a_scheduled_job_id_is_random(build: Build) -> None:
    await build(("database", "jobs"), app_key=None)  # no auth: no APP_KEY needed
    from bast.jobs import scheduler

    key = "schedule:nightly@2026-12-07T03:00Z"
    assert scheduler.job_id_for(key) != scheduler.job_id_for(key)
    assert len(scheduler.job_id_for(key)) == 22


@pytest.mark.parametrize("weak", ["", "8-bytes!"])
async def test_an_empty_or_short_app_key_gives_random_scheduled_job_ids(build: Build, weak: str) -> None:
    await build(("database", "jobs"), app_key=SecretStr(weak))  # no auth: nothing refuses the key at startup
    from bast.jobs import scheduler

    key = "schedule:nightly@2026-12-07T03:00Z"
    assert scheduler.job_id_for(key) != scheduler.job_id_for(key)


async def test_a_32_byte_app_key_gives_the_same_scheduled_job_id(build: Build) -> None:
    await build(("database", "jobs"), app_key=SecretStr("k" * 32))
    from bast.jobs import scheduler

    key = "schedule:nightly@2026-12-07T03:00Z"
    assert scheduler.job_id_for(key) == scheduler.job_id_for(key)


@pytest.mark.parametrize("weak", ["", "8-bytes!"])
async def test_an_empty_or_short_app_key_signs_nothing_as_if_unset(build: Build, weak: str) -> None:
    await build(("database", "jobs"), app_key=SecretStr(weak))
    from bast.jobs.envelope import derived_key

    assert derived_key(b"bast.jobs") is None and derived_key(b"bast.schedule") is None
    await run_due([entry()], since=epoch(2026, 12, 7, 2, 59), until=epoch(2026, 12, 7, 3, 0))
    [envelope] = await queued()
    assert envelope.signature is None


async def test_queue_as_takes_a_job_id(build: Build) -> None:
    await build()
    from bast.jobs.job import queue_as

    ref = ActorRef(type="system", id="schedule:x", organization_id=None)
    first = await queue_as(shop().ScheduledTick, {}, ref, job_id="given-id-0123456789abc")
    assert (first.job_id, first.queued) == ("given-id-0123456789abc", True)
    second = await queue_as(shop().ScheduledTick, {"label": "other"}, ref, job_id="given-id-0123456789abc")
    assert (second.job_id, second.queued) == ("given-id-0123456789abc", False)  # already queued: nothing stored
    assert [e.job_id for e in await queued()] == ["given-id-0123456789abc"]
    random = await queue_as(shop().ScheduledTick, {}, ref)
    assert random.queued is True and random.job_id != first.job_id


async def test_out_of_time_at_a_page_boundary_is_logged_as_out_of_time(
    build: Build, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The budget ends just as the first page is done: the next page is not read (a read with no
    time left would time out), and the warning says how far the entry got."""
    await build(ORGS)
    from bast.jobs import scheduler

    await make_organizations(4)
    monkeypatch.setattr(scheduler, "ORGANIZATION_PAGE", 2)
    monkeypatch.setattr(scheduler, "FANOUT_CONCURRENCY", 2)
    checks = 0

    def out_of_time(self: object) -> bool:
        nonlocal checks
        checks += 1
        return checks > 2  # before the first page, its one batch, then the budget is spent

    def time_left(self: object) -> float:
        return 0.0 if checks >= 2 else 50.0

    monkeypatch.setattr(scheduler._Pass, "out_of_time", out_of_time)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(scheduler._Pass, "time_left", time_left)  # pyright: ignore[reportPrivateUsage]
    with caplog.at_level(logging.DEBUG, logger="bast.jobs"):
        ids = await run_due(
            [entry(per_organization=True)], since=epoch(2026, 12, 7, 2, 59), until=epoch(2026, 12, 7, 3, 0), budget=50
        )
    assert len(ids) == 2
    assert "schedule entry 'nightly': out of time this pass after 2 runs; the next pass continues" in caplog.text
    assert "TimeoutError" not in caplog.text


async def test_a_page_read_with_no_budget_left_is_never_started(
    build: Build, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await build(ORGS)
    from bast.jobs import scheduler

    await make_organizations(3)
    reads = 0
    real = scheduler._organization_page  # pyright: ignore[reportPrivateUsage]

    async def counted(entry: Schedule, after: int) -> list[int]:
        nonlocal reads
        reads += 1
        return await real(entry, after)

    monkeypatch.setattr(scheduler, "_organization_page", counted)
    window = {"since": epoch(2026, 12, 7, 2, 59), "until": epoch(2026, 12, 7, 3, 0)}
    with caplog.at_level(logging.DEBUG, logger="bast.jobs"):
        assert await run_due([entry(per_organization=True)], **window, budget=0) == []
    assert reads == 0
    assert "schedule entry 'nightly': out of time this pass after 0 runs; the next pass continues" in caplog.text
    assert "TimeoutError" not in caplog.text
    assert len(await run_due([entry(per_organization=True)], **window)) == 3  # the next pass queues them


class SilentServer:
    """A server that accepts connections and never answers (a database that hangs)."""

    def __init__(self) -> None:
        self.connected = 0
        self.server: asyncio.Server | None = None

    async def __aenter__(self) -> int:
        async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            self.connected += 1
            try:
                while await reader.read(1024):
                    pass
            finally:
                writer.close()

        self.server = await asyncio.start_server(silent, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def __aexit__(self, *exc: object) -> None:
        assert self.server is not None
        self.server.close()


async def test_a_hung_database_skips_only_the_per_organization_entry_within_the_budget(
    fresh_process: None, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    from bast import Bast, Settings
    from bast.database import engine as bast_db
    from tests.jobs.conftest import APP_MODULE, SECRET

    silent = SilentServer()
    async with silent as port:
        app = Bast(
            modules=[APP_MODULE],
            features=ORGS,
            settings=Settings(
                database_url=f"postgresql+asyncpg://app:pw@127.0.0.1:{port}/app", app_key=SECRET, queue_driver="memory"
            ),
        )
        jobs = runtime()
        jobs.clock = clock
        jobs.driver.clock = clock  # pyright: ignore[reportAttributeAccessIssue]
        try:
            started = asyncio.get_running_loop().time()
            with caplog.at_level(logging.DEBUG, logger="bast.jobs"):
                ids = await asyncio.wait_for(
                    run_due(
                        [entry("each", per_organization=True), entry("plain")],
                        since=epoch(2026, 12, 7, 2, 59),
                        until=epoch(2026, 12, 7, 3, 0),
                        budget=0.3,
                    ),
                    timeout=10,
                )
            elapsed = asyncio.get_running_loop().time() - started
        finally:
            await jobs.close()
            await asyncio.wait_for(app.database.engine.dispose(), timeout=5)
            bast_db.reset()
    assert silent.connected >= 1  # the read did reach the (silent) database
    assert elapsed < 3.0, elapsed  # the budget plus the read's cleanup grace (0.3 + 0.5 s), far below a hang
    [envelope] = await asyncio.sleep(0, result=jobs.driver.queued())  # pyright: ignore[reportAttributeAccessIssue]
    assert ids == [envelope.job_id] and envelope.actor.id == "schedule:plain"
    assert "schedule entry 'each': skipped this pass (TimeoutError)" in caplog.text


async def test_a_read_whose_cleanup_hangs_after_the_timeout_does_not_hold_the_pass(
    build: Build, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A cancelled read whose session cleanup needs the (hung) network: the pass does not wait for it."""
    await build(ORGS)
    from bast.jobs import scheduler

    cleaned = asyncio.Event()

    async def hang_then_slow_cleanup(*args: object, **kwargs: object) -> list[int]:
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.shield(asyncio.sleep(5))  # a rollback over a connection that never answers
            cleaned.set()
        return []

    monkeypatch.setattr(scheduler, "_organization_page", hang_then_slow_cleanup)
    started = asyncio.get_running_loop().time()
    with caplog.at_level(logging.DEBUG, logger="bast.jobs"):
        ids = await asyncio.wait_for(
            run_due(
                [entry("each", per_organization=True), entry("plain")],
                since=epoch(2026, 12, 7, 2, 59),
                until=epoch(2026, 12, 7, 3, 0),
                budget=0.2,
            ),
            timeout=10,
        )
    assert asyncio.get_running_loop().time() - started < 3.0  # not the 5 s cleanup: 0.7 s, plus room for a busy CI
    assert not cleaned.is_set()  # still cleaning up, in the background
    [envelope] = await queued()
    assert ids == [envelope.job_id] and envelope.actor.id == "schedule:plain"
    assert "schedule entry 'each': skipped this pass (TimeoutError)" in caplog.text


async def test_a_pass_cancelled_during_an_organization_read_cancels_the_read(
    build: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    await build(ORGS)
    from bast.jobs import scheduler

    started, cancelled = asyncio.Event(), asyncio.Event()

    async def hang(*args: object, **kwargs: object) -> list[int]:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return []

    monkeypatch.setattr(scheduler, "_organization_page", hang)
    task = asyncio.create_task(
        run_due([entry(per_organization=True)], since=epoch(2026, 12, 7, 2, 59), until=epoch(2026, 12, 7, 3, 0), budget=30)
    )
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(cancelled.wait(), timeout=2)  # not left running behind the pass


async def test_a_pass_cancelled_during_the_cleanup_grace_still_holds_the_read(
    build: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass cancelled (the scheduler shutting down) while a timed-out read is in its cleanup grace:
    the read is still held until its cleanup ends, so it is not garbage-collected mid-cleanup."""
    await build(ORGS)
    from bast.jobs import scheduler

    cleaning, release = asyncio.Event(), asyncio.Event()

    async def hang_then_slow_cleanup(*args: object, **kwargs: object) -> list[int]:
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await asyncio.shield(release.wait())  # a rollback over a connection that never answers
        return []

    monkeypatch.setattr(scheduler, "_organization_page", hang_then_slow_cleanup)
    # Another test's read may still be cleaning up: only this test's read is looked at.
    held_before = set(scheduler._abandoned)  # pyright: ignore[reportPrivateUsage]
    task = asyncio.create_task(
        run_due([entry(per_organization=True)], since=epoch(2026, 12, 7, 2, 59), until=epoch(2026, 12, 7, 3, 0), budget=0.1)
    )
    await asyncio.wait_for(cleaning.wait(), timeout=5)  # timed out, cancelled: now in its cleanup grace
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    [read] = scheduler._abandoned - held_before  # pyright: ignore[reportPrivateUsage]
    assert not read.done()
    release.set()
    await asyncio.wait_for(asyncio.wait({read}), timeout=5)
    await asyncio.sleep(0)  # its done-callback runs
    assert read not in scheduler._abandoned  # pyright: ignore[reportPrivateUsage]
