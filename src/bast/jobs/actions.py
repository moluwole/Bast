"""Reading a job's status: the `job_status` action, served as `POST /api/jobs/status` and the GraphQL
query `jobStatus(jobId:)`.

Who may read a status is decided in `handle()`, from the stored status. The action's own policy,
"jobs.status", lets every caller in: it is "public" in all but name, because the doors ignore the
organization header for a policy named "public" (every such action runs in no organization), and
this action must know the organization the caller acts in:

- without the `auth` feature, anyone holding the job id;
- the actor that queued the job (the same type, id and organization), unless it was queued by a
  system or anonymous actor (scheduled jobs and the like: they have no one to ask);
- with `organizations` on, a caller acting in the job's organization who passes the policy
  "jobs.view" (owners and admins of that organization).

Every refusal, an unknown id and a status that cannot be read answer the same `NotFound`, so
nobody learns from the answer which ids exist.
"""

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ValidationError

from bast import policies
from bast._context import Actor, Context
from bast.actions import Action
from bast.actors import ref_of
from bast.errors import NotFound, PolicyDenied
from bast.hooks import get_hooks
from bast.jobs.envelope import JobState, JobStatus
from bast.jobs.runtime import runtime
from bast.policies import register_builtin

_QUEUER_TYPES = frozenset({"user", "api_key", "agent"})
"""The actors whose own jobs are theirs to read; a system or anonymous queuer is not an identity."""


def _can_view(actor: Actor, record: Any | None = None) -> bool:
    return actor.has_role("owner") or actor.has_role("admin")


def _anyone(actor: Actor, record: Any | None = None) -> bool:
    return True


register_builtin("jobs.view", _can_view)
register_builtin("jobs.status", _anyone)


class JobStatusOut(BaseModel):
    """What a caller may know about a job: never its inputs, its queue or who queued it."""

    id: str
    name: str
    state: JobState
    attempts: int
    done: int | None
    total: int | None
    note: str | None
    error: str | None
    created_at: datetime
    finished_at: datetime | None


MAX_JOB_ID_LENGTH = 128
"""A longer id is no job's (ids are 22 characters): NotFound without a lookup."""


def _time(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


def _present(status: JobStatus) -> JobStatusOut:
    return JobStatusOut(
        id=status.id,
        name=status.name,
        state=status.state,
        attempts=status.attempts,
        done=status.done,
        total=status.total,
        note=status.note,
        error=status.error,
        created_at=_time(status.created_at),
        finished_at=None if status.finished_at is None else _time(status.finished_at),
    )


async def _may_read(ctx: Context, status: JobStatus) -> bool:
    features = get_hooks().features
    if "auth" not in features:
        return True
    queuer = status.queued_by
    if queuer.type in _QUEUER_TYPES and queuer.id is not None and ref_of(ctx.actor, ctx.organization_id) == queuer:
        return True
    if "organizations" in features and status.organization_id is not None:
        if ctx.organization_id == status.organization_id:
            try:
                await policies.check("jobs.view", ctx.actor)
            except PolicyDenied:
                return False
            return True
    return False


class JobStatusQuery(Action):
    """Read a job's state and progress, by the id it was queued with."""

    name = "job_status"
    policy = "jobs.status"
    mutates = False
    requires = ("jobs",)
    path = "/jobs/status"

    async def handle(self, ctx: Context, job_id: str) -> JobStatusOut:
        if len(job_id) > MAX_JOB_ID_LENGTH:
            raise NotFound()
        try:
            status = await runtime().driver.get_status(job_id)
        except ValueError:
            status = None  # stored, but not a status: the same as no job
        if status is None or not await _may_read(ctx, status):
            raise NotFound()
        try:
            return _present(status)
        except (TypeError, ValueError, ValidationError, OverflowError, OSError):
            raise NotFound() from None  # a status of the wrong types: the same as no job
