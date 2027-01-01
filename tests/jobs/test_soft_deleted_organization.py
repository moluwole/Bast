"""A soft-deleted organization's jobs (ClickUp 17tnw2bu95x, G38 part 2, Task 9): the scheduler queues no
per-organization fire for it, and the runner refuses a job queued in it before it was deleted, whoever its actor
is, as it refuses a member who left (parked "denied", audited, never run). Restored, its jobs run again."""

from datetime import UTC, datetime

from bast._context import Actor, context
from bast.actions import registry
from bast.auth import ApiKey, User, hash_password, new_api_key
from bast.jobs import run_pending
from bast.jobs.runtime import runtime
from bast.jobs.schedule import Schedule
from bast.jobs.scheduler import run_due
from bast.organizations import Membership, Organization
from bast.pipeline import run_action
from tests.jobs.conftest import SYSTEM, Build, audit_entries, both_drivers, queued, shop

ORGS = ("database", "auth", "organizations", "audit", "jobs")


def epoch(*args: int) -> float:
    return datetime(*args, tzinfo=UTC).timestamp()


WINDOW = {"since": epoch(2026, 12, 7, 2, 59), "until": epoch(2026, 12, 7, 3, 0)}


def entry(name: str = "nightly", **kw: object) -> Schedule:
    return Schedule(name, shop().ScheduledTick, "0 3 * * *", **kw)  # pyright: ignore[reportArgumentType]


async def organizations(*slugs: str) -> list[int]:
    async with context(actor=SYSTEM, org=None):
        made = [Organization(name=slug, slug=slug) for slug in slugs]
        for organization in made:
            await organization.save()
    return [organization.id for organization in made]


async def soft_delete(org_id: int) -> None:
    async with context(actor=SYSTEM, org=None):
        await (await Organization.find_or_fail(org_id)).soft_delete()


async def restore(org_id: int) -> None:
    async with context(actor=SYSTEM, org=None):
        await (await Organization.with_deleted().where(id=org_id).first_or_fail()).restore()


async def place_order(actor: Actor, org_id: int) -> str:
    job_id: str = await run_action(registry["place_order"], {"label": "x"}, actor=actor, organization_id=org_id, via="rest")
    return job_id


async def editor_in(org_id: int) -> Actor:
    async with context(actor=SYSTEM, org=None):
        user = User(email="ada@x.io", password_hash=hash_password("correct horse"), name="Ada")
        await user.save()
        await Membership(user_id=user.id, organization_id=org_id, role="editor").save()
    return Actor(type="user", id=str(user.id), roles=frozenset({"editor"}))


async def editor_key_in(org_id: int) -> Actor:
    _, prefix, secret_hash = new_api_key()
    async with context(actor=SYSTEM, org=None):
        key = ApiKey(name="ci", prefix=prefix, secret_hash=secret_hash, role="editor", organization_id=org_id)
        await key.save()
    return Actor(type="api_key", id=str(key.id), roles=frozenset({"editor"}))


@both_drivers
async def test_scheduler_skips_and_runner_refuses_a_soft_deleted_org(build: Build) -> None:
    await build(ORGS)
    a, b, c = await organizations("a", "b", "c")
    await soft_delete(b)
    assert len(await run_due([entry(per_organization=True)], **WINDOW)) == 2
    assert sorted(e.organization_id or 0 for e in await queued()) == [a, c]

    # Queued in `c` before it was deleted: a fixed-organization fire (the system actor), a member's job and an
    # API key's job. Each is refused when it runs, as a removed member's is.
    await run_due([entry("fixed", organization=c)], **WINDOW)
    member_job = await place_order(await editor_in(c), c)
    key_job = await place_order(await editor_key_in(c), c)
    await soft_delete(c)
    shop().runs.clear()
    assert await run_pending() == 5  # a's tick runs; the four queued in c are refused
    assert [(run.job, run.organization_id) for run in shop().runs] == [("scheduled_tick", a)]
    parked = {status.id: (status.state, status.error) for status in await runtime().driver.parked()}
    assert parked[member_job] == ("denied", "CallerDenied")
    assert parked[key_job] == ("denied", "CallerDenied")
    assert sorted(parked.values()) == [("denied", "CallerDenied")] * 4
    denied = [(e.organization_id, e.outcome) for e in await audit_entries(via="job") if e.outcome == "denied"]
    assert denied == [(c, "denied")] * 4


@both_drivers
async def test_a_restored_organization_is_scheduled_and_its_jobs_run_again(build: Build) -> None:
    await build(ORGS)
    [a] = await organizations("a")
    await soft_delete(a)
    assert await run_due([entry(per_organization=True)], **WINDOW) == []
    await restore(a)
    assert len(await run_due([entry(per_organization=True)], **WINDOW)) == 1
    assert await run_pending() == 1
    assert [(run.job, run.organization_id) for run in shop().runs] == [("scheduled_tick", a)]
