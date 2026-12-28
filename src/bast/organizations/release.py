"""Releasing held invitations: the after-commit handler of `release_invitations` (`bast.organizations.actions`).

It declares no action. It turns the ids of an organization's held invitations into one delivery each: a job with the
`jobs` feature, otherwise the internal action `deliver_invitation` run after the caller's commit. What it builds are
the inputs of those deliveries, never an answer to a client.
"""

import logging
from typing import Any

from bast.actions import spec_for
from bast.actors import ref_of
from bast.errors import logged
from bast.events import register_builtin
from bast.hooks import get_hooks
from bast.organizations.actions import (
    DELIVERY_ACTOR,
    RELEASE_EVENT,
    RELEASE_INLINE_LIMIT,
    DeliverInvitation,
    held_invitation_ids,
)

logger = logging.getLogger("bast.organizations")


async def release(payload: dict[str, Any]) -> None:
    """The handler of `RELEASE_EVENT`, after the caller's commit: one delivery per invitation still held in the
    payload's organization, each in a transaction of its own (without `jobs`, at most RELEASE_INLINE_LIMIT). A
    failure is logged by type and leaves that invitation held, for the next release; the rest go on."""
    from bast.pipeline import run_action

    organization_id: int = payload["organization_id"]
    jobs = get_hooks().jobs is not None
    held = await held_invitation_ids(organization_id, None if jobs else RELEASE_INLINE_LIMIT + 1)
    if not jobs and len(held) > RELEASE_INLINE_LIMIT:
        held = held[:RELEASE_INLINE_LIMIT]
        logger.warning(
            "Organization %d has more than %d held invitations: the rest stay held until the next "
            "release_invitations (the jobs feature delivers them all)",
            organization_id, RELEASE_INLINE_LIMIT,
        )  # fmt: skip
    for invitation_id in held:
        inputs = {"invitation_id": invitation_id}
        try:
            if jobs:
                from bast.jobs.job import queue_as
                from bast.organizations.delivery_job import DeliverInvitationJob

                await queue_as(DeliverInvitationJob, inputs, ref_of(DELIVERY_ACTOR, organization_id))
            else:
                await run_action(
                    spec_for(DeliverInvitation), inputs, actor=DELIVERY_ACTOR, organization_id=organization_id,
                    via="internal",
                )  # fmt: skip
        except Exception as exc:  # by type only; the invitation stays held, and the next release tries again
            logger.error("Invitation %d was not released: %s", invitation_id, type(exc).__name__, extra=logged(exc))


register_builtin(RELEASE_EVENT, release)
