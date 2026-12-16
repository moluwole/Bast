"""A job taking its organization from an argument, in an app with public ids (`public_ids` read from
config/app.py): dispatched with the organization's public id it runs there, its `handle` gets the primary
key, and another organization's public id is refused when it is queued."""

import sys
from collections.abc import AsyncIterator

import pytest

from bast._context import context
from bast.errors import InvalidInput
from bast.hooks import OrganizationNotFound
from bast.jobs import run_pending
from bast.models import registry
from bast.organizations import Organization
from tests.conftest import ALL_FEATURES
from tests.jobs.conftest import JOBS, SYSTEM, Build, queued

MODULE = "tests.apps.org_argument_jobs"
CONFIG = "tests.apps.public_ids_config"


@pytest.fixture(autouse=True)
async def _without_public_ids_after() -> AsyncIterator[None]:
    yield
    registry.configure(features=frozenset(ALL_FEATURES))  # the next test's models without public ids


async def _orgs(build: Build) -> tuple[Organization, Organization]:
    await build((*JOBS, "organizations"), modules=[MODULE], config_package=CONFIG)
    async with context(actor=SYSTEM, org=None):
        a, b = Organization(name="A", slug="a"), Organization(name="B", slug="b")
        await a.save()
        await b.save()
        return a, b


async def test_a_job_named_by_its_organizations_public_id_runs_there_with_the_key(build: Build) -> None:
    a, _ = await _orgs(build)
    job = sys.modules[MODULE].NoteInOrganization
    async with context(actor=SYSTEM, org=a.id):
        await job.dispatch(organization_id=str(a.uid))  # pyright: ignore[reportAttributeAccessIssue]

    assert await run_pending() == 1
    assert sys.modules[MODULE].runs == [{"organization_id": a.id, "argument": a.id}]


async def test_another_organizations_public_id_or_an_integer_is_refused_when_queued(build: Build) -> None:
    a, b = await _orgs(build)
    job = sys.modules[MODULE].NoteInOrganization

    with pytest.raises(OrganizationNotFound):
        async with context(actor=SYSTEM, org=a.id):
            await job.dispatch(organization_id=str(b.uid))  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(InvalidInput) as refused:
        async with context(actor=SYSTEM, org=a.id):
            await job.dispatch(organization_id=a.id)
    assert refused.value.details[0]["msg"] == "Input should be a valid Organization id (a UUID)"  # pyright: ignore[reportIndexIssue, reportOptionalSubscript]

    assert await queued() == []
