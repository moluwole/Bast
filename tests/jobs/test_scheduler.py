"""The scheduler: every fire of every entry is queued once, even with several schedulers running."""

import asyncio
import logging
from datetime import UTC, datetime

import httpx
import pytest

from bast._context import context
from bast.auth import issue_access_token
from bast.jobs.envelope import ActorRef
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
    assert (MAX_CATCH_UP_MINUTES, CLAIM_TTL) == (60, 172_800)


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
    calls = 0

    async def flaky(job: type, inputs: dict[str, object], ref: ActorRef) -> str:  # pyright: ignore[reportMissingTypeArgument,reportUnknownParameterType]
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("redis://:hunter2@cache.internal:6379 refused")
        return await real(job, inputs, ref)  # pyright: ignore[reportUnknownArgumentType]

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
