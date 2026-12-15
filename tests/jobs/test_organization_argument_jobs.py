"""A job whose action takes its organization from an argument (`organization_argument`): queued in an
organization, it must name that one. Another is refused when it is queued, and (should one reach the queue
anyway) parked "denied" when it runs, as the pipeline refuses it."""

import sys

import pytest

from bast._context import context
from bast.actors import ActorRef
from bast.hooks import OrganizationNotFound
from bast.jobs import run_pending
from bast.jobs.job import queue_as
from bast.organizations import Organization
from bast.jobs.envelope import JobStatus
from bast.jobs.runtime import runtime
from tests.jobs.conftest import JOBS, SYSTEM, Build, audit_entries, queued

MODULE = "tests.apps.org_argument_jobs"


async def status_of(job_id: str) -> JobStatus:
    status = await runtime().driver.get_status(job_id)
    assert status is not None
    return status


async def _orgs() -> tuple[int, int]:
    async with context(actor=SYSTEM, org=None):
        a, b = Organization(name="A", slug="a"), Organization(name="B", slug="b")
        await a.save()
        await b.save()
        return a.id, b.id


async def _build(build: Build) -> tuple[int, int]:
    await build((*JOBS, "organizations"), modules=[MODULE])
    return await _orgs()


async def test_a_job_naming_its_own_organization_runs_in_it(build: Build) -> None:
    a, _ = await _build(build)
    job = sys.modules[MODULE].NoteInOrganization
    async with context(actor=SYSTEM, org=a):
        await job.dispatch(organization_id=a)

    assert await run_pending() == 1
    assert sys.modules[MODULE].runs == [{"organization_id": a, "argument": a}]


async def test_a_job_naming_another_organization_is_refused_when_queued(build: Build) -> None:
    a, b = await _build(build)
    job = sys.modules[MODULE].NoteInOrganization

    with pytest.raises(OrganizationNotFound):
        async with context(actor=SYSTEM, org=a):
            await job.dispatch(organization_id=b)
    with pytest.raises(OrganizationNotFound):
        await job.dispatch(organization_id=b)  # outside a context: it would run in no organization

    assert await queued() == []


async def test_a_queued_job_naming_another_organization_is_parked_denied(build: Build) -> None:
    a, b = await _build(build)
    job = sys.modules[MODULE].NoteInOrganization
    done = await queue_as(job, {"organization_id": b}, ActorRef(type="system", id="test", organization_id=a))

    assert await run_pending() == 1
    status = await status_of(done.job_id)
    assert (status.state, status.error) == ("denied", "OrganizationNotFound")
    assert sys.modules[MODULE].runs == []
    assert [(e.outcome, e.error) for e in await audit_entries(via="job")] == [("denied", "PolicyDenied")]
