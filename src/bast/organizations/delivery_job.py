"""`invitations.deliver`: one held invitation delivered by a worker, queued by `release_invitations` with the `jobs`
feature (imported only then: `bast.modules.organizations`)."""

from bast._context import Context
from bast.auth.actions import KeyId
from bast.jobs.job import Job
from bast.organizations.actions import deliver_held
from bast.organizations.results import DeliverInvitationResult


class DeliverInvitationJob(Job):
    """Deliver one held invitation of the organization the job runs in."""

    name = "invitations.deliver"
    policy = "invitations.deliver"
    requires = ("auth", "organizations", "mail")
    retries = 3
    backoff = 30.0

    async def handle(self, ctx: Context, invitation_id: KeyId) -> DeliverInvitationResult:
        return await deliver_held(ctx, invitation_id)
