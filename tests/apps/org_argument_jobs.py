"""A job taking its organization from an argument, for tests/jobs/test_organization_argument_jobs.py (built
beside tests/apps/jobshop.py, whose `jobs.anyone` policy it uses)."""

from typing import Any

from bast import Context
from bast.jobs import Job

runs: list[dict[str, Any]] = []


class NoteInOrganization(Job):
    """Record the organization the job ran in."""

    policy = "jobs.anyone"
    organization_argument = "organization_id"

    async def handle(self, ctx: Context, organization_id: int) -> None:
        runs.append({"organization_id": ctx.organization_id, "argument": organization_id})
