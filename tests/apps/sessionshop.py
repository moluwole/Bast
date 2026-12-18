"""The credential-step test app (tests/auth/test_credential_steps.py): an app that signs callers in with its own
session tokens (`AppSession`, a hashed token per sign-in, with its own expiry), through the public credential
step (`Bast(credential_steps=...)`), on every door.

- `who_am_i` (signed in, read-only, also an MCP tool) answers the caller, its organization and the credential id;
- `owner_only` needs the organization role "owner";
- `end_session` ends exactly the session the call came with (`ctx.credential_id`);
- `queue_who` queues `RecordWho`, which records who it ran as and its credential id (in `runs`), and needs
  the role "owner";
- `public_who` (public) answers who is calling, and `raise_alert` raises the GraphQL subscription
  `alerts.raised` (the realtime topic `shop.alerts` is for signed-in callers too);
- `own_denial` has a policy that refuses with an error of its own (`OwnDenial`), for anyone;
- `refusal_seen` (public) answers the code of the refused credential it came with (`ctx.credential_refusal`), and
  `peek`'s policy records what `bast.auth.credential_refusal()` answers inside it (in `peeked`), then allows;
- `raise_flip` (public) raises the GraphQL subscription `flips.raised`, whose policy allows anyone while
  `flips_open[0]` is True and no one otherwise (checked again at each push).

A session stores the user's `session_generation` at sign-in, so signing out everywhere ends it.

It declares its model itself, so it is built with the `fresh_process` fixture.
"""

from datetime import datetime
from typing import Any

from bast import Action, Context, Job, Model, field, policy
from bast.errors import PolicyDenied
from bast._context import Actor
from bast.events import CREDENTIALS_CHANGED
from bast.realtime import channel
from bast.subscriptions import subscription

runs: list[tuple[Actor, int | None, str | None]] = []
peeked: list[str | None] = []
flips_open: list[bool] = [True]

subscription("alerts.raised", policy="authenticated")
subscription("flips.raised", policy="sessions.flip")
channel("shop.alerts", policy="authenticated")  # a realtime topic for signed-in callers


class AppSession(Model):
    token_hash: str = field(max_length=64, unique=True)
    uid: str = field(max_length=40, unique=True)
    user_id: int
    generation: int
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
                # The user's open sockets are re-checked now, not at REALTIME_RECHECK_INTERVAL.
                ctx.emit(CREDENTIALS_CHANGED, {"actor_type": "user", "actor_id": str(session.user_id)})
        return {"ended": ended}


class RecordWho(Job):
    """Record who it runs as: the queuing user, looked up again."""

    policy = "sessions.owner"

    async def handle(self, ctx: Context) -> None:
        runs.append((ctx.actor, ctx.organization_id, ctx.credential_id))


class QueueWho(Action):
    """Queue `RecordWho` as the caller."""

    policy = "authenticated"

    async def handle(self, ctx: Context) -> dict[str, bool]:
        await RecordWho.dispatch()
        return {"queued": True}


class PublicWho(Action):
    """Who is calling, for anyone."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> dict[str, Any]:
        return {"type": ctx.actor.type, "id": ctx.actor.id, "organization_id": ctx.organization_id, "credential_id": ctx.credential_id}


class RaiseAlert(Action):
    """Raise the `alerts.raised` subscription."""

    policy = "authenticated"

    async def handle(self, ctx: Context, text: str) -> dict[str, bool]:
        ctx.emit("alerts.raised", {"text": text})
        return {"ok": True}


class OwnDenial(PolicyDenied):
    """The `sessions.own_denial` policy's own refusal."""

    code = "own_denial"


@policy("sessions.own_denial")
def _own_denial(actor: Actor, record: Any | None) -> bool:
    raise OwnDenial()


class OwnDenialAction(Action):
    """Refused by its policy's own error, for anyone."""

    name = "own_denial"
    policy = "sessions.own_denial"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> dict[str, bool]:
        return {"ok": True}


class RefusalSeen(Action):
    """The code of the refused credential the call came with, for anyone."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> dict[str, str | None]:
        refusal = ctx.credential_refusal
        return {"refusal": None if refusal is None else refusal.code}


@policy("sessions.peek")
def _peek(actor: Actor, record: Any | None) -> bool:
    from bast.auth import credential_refusal

    refusal = credential_refusal()
    peeked.append(None if refusal is None else refusal.code)
    return True


class Peek(Action):
    """Allowed by a policy that records the refused credential it sees."""

    policy = "sessions.peek"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> dict[str, bool]:
        return {"ok": True}


@policy("sessions.flip")
def _flip(actor: Actor, record: Any | None) -> bool:
    return flips_open[0]


class RaiseFlip(Action):
    """Raise the `flips.raised` subscription, for anyone."""

    policy = "public"

    async def handle(self, ctx: Context, text: str) -> dict[str, bool]:
        ctx.emit("flips.raised", {"text": text})
        return {"ok": True}
