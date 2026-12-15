"""The credential-step test app (tests/auth/test_credential_steps.py): an app that signs callers in with its own
session tokens (`AppSession`, a hashed token per sign-in, with its own expiry), through the public credential
step (`Bast(credential_steps=...)`), on every door.

- `who_am_i` (signed in, read-only, also an MCP tool) answers the caller, its organization and the credential id;
- `owner_only` needs the organization role "owner";
- `end_session` ends exactly the session the call came with (`ctx.credential_id`);
- `queue_who` queues `RecordWho`, which records who it ran as (in `runs`), and needs the role "owner".

It declares its model itself, so it is built with the `fresh_process` fixture.
"""

from datetime import datetime
from typing import Any

from bast import Action, Context, Job, Model, field, policy
from bast._context import Actor

runs: list[tuple[Actor, int | None]] = []


class AppSession(Model):
    token_hash: str = field(max_length=64, unique=True)
    uid: str = field(max_length=40, unique=True)
    user_id: int
    expires_at: datetime

    class Meta:
        global_model = True


@policy("sessions.owner")
def _owner(actor: Actor, record: Any | None) -> bool:
    return "owner" in actor.roles


class WhoAmI(Action):
    """Who is calling, in which organization, with which credential."""

    policy = "authenticated"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> dict[str, Any]:
        actor = ctx.actor
        return {
            "type": actor.type,
            "id": actor.id,
            "roles": sorted(actor.roles),
            "organization_id": ctx.organization_id,
            "credential_id": ctx.credential_id,
        }


class OwnerOnly(Action):
    """Only an organization owner may run it."""

    policy = "sessions.owner"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> dict[str, bool]:
        return {"ok": True}


class EndSession(Action):
    """End the session this call came with, and no other."""

    policy = "authenticated"

    async def handle(self, ctx: Context) -> dict[str, int]:
        ended = 0
        if ctx.credential_id is not None:
            session = await AppSession.where(uid=ctx.credential_id).first()
            if session is not None:
                await session.delete()
                ended = 1
        return {"ended": ended}


class RecordWho(Job):
    """Record who it runs as: the queuing user, looked up again."""

    policy = "sessions.owner"

    async def handle(self, ctx: Context) -> None:
        runs.append((ctx.actor, ctx.organization_id))


class QueueWho(Action):
    """Queue `RecordWho` as the caller."""

    policy = "authenticated"

    async def handle(self, ctx: Context) -> dict[str, bool]:
        await RecordWho.dispatch()
        return {"queued": True}
