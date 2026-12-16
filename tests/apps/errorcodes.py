"""The error-codes test app (tests/test_error_codes.py): one action for each refusal Bast answers itself, each also an
MCP tool, so the `ERROR_CODES` setting can be seen renaming Bast's codes on every door.

- `who_am_i` (signed in, read-only) answers the caller;
- `owner_only` (mutating, audited) is refused by its policy for anyone but an organization owner;
- `note_get` takes a `Note` record: a missing id is refused by Bast's own record load;
- `note_create` takes a title of at least one character: an empty one is invalid input;
- `in_org` takes its organization from its `organization_id` argument (`organization_argument`);
- `ping` (public, read-only) may be called once a minute per caller: a second call is rate limited;
- the GraphQL subscription `notes.added` is for owners only (`errorcodes.owner`);
- `verified_only` (mutating, audited) and the job `verified_job` are guarded by the policy `verified`, which refuses a
  user whose id is in `UNVERIFIED` by raising `EmailNotVerified`, a `PolicyDenied` of the app's own (code
  `EMAIL_NOT_VERIFIED`, 403); the GraphQL subscription `notes.verified` is guarded by it too.

It declares its model itself, so it is built with the `fresh_process` fixture.
"""

from typing import Annotated, Any

from pydantic import Field

from bast import Action, Context, Job, Model, RateLimit, field, policy
from bast._context import Actor
from bast.errors import PolicyDenied
from bast.subscriptions import subscription


subscription("notes.added", policy="errorcodes.owner")
subscription("notes.verified", policy="verified")

UNVERIFIED: set[str] = set()
"""The ids of the users whose email is not verified: a test adds the user's id to it."""
refused: list[str] = []
"""The users the `verified` policy refused, in order."""
ran: list[str] = []
"""The users `verified_job` ran as."""


class EmailNotVerified(PolicyDenied):
    """The caller's email address is not verified yet (403, `EMAIL_NOT_VERIFIED`, the app's own code)."""

    code = "EMAIL_NOT_VERIFIED"
    default_message = "Verify your email address first"


class Note(Model):
    title: str = field(max_length=100)


@policy("errorcodes.owner")
def _owner(actor: Actor, record: Any | None) -> bool:
    return "owner" in actor.roles


@policy("verified")
def _verified(actor: Actor, record: Any | None) -> bool:
    if actor.id in UNVERIFIED:
        refused.append(str(actor.id))
        raise EmailNotVerified()
    return True


class WhoAmI(Action):
    """Who is calling."""

    policy = "authenticated"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> dict[str, Any]:
        return {"type": ctx.actor.type, "id": ctx.actor.id}


class OwnerOnly(Action):
    """Only an organization owner may run it."""

    policy = "errorcodes.owner"
    tool = True

    async def handle(self, ctx: Context) -> dict[str, bool]:
        return {"ok": True}


class NoteGet(Action):
    """One note, by its id."""

    policy = "authenticated"
    mutates = False
    tool = True

    async def handle(self, ctx: Context, note: Note) -> dict[str, Any]:
        return {"id": note.id, "title": note.title}


class NoteCreate(Action):
    """A new note, with a title of at least one character."""

    policy = "authenticated"
    tool = True

    async def handle(self, ctx: Context, title: Annotated[str, Field(min_length=1, max_length=100)]) -> dict[str, Any]:
        note = Note(title=title)
        await note.save()
        return {"id": note.id, "title": note.title}


class InOrg(Action):
    """`who_am_i`, in the organization its `organization_id` argument names (not the header)."""

    policy = "authenticated"
    mutates = False
    tool = True
    organization_argument = "organization_id"

    async def handle(self, ctx: Context, organization_id: int) -> dict[str, Any]:
        return {"id": ctx.actor.id, "organization_id": ctx.organization_id}


class Ping(Action):
    """Answer, at most once a minute per caller."""

    policy = "public"
    mutates = False
    tool = True
    rate_limits = (RateLimit("1/minute"),)

    async def handle(self, ctx: Context) -> dict[str, bool]:
        return {"ok": True}


class VerifiedOnly(Action):
    """Only a user with a verified email address may run it."""

    policy = "verified"
    tool = True

    async def handle(self, ctx: Context) -> dict[str, bool]:
        return {"ok": True}


class VerifiedJob(Job):
    """Record who ran it; only a user with a verified email address may."""

    policy = "verified"

    async def handle(self, ctx: Context) -> None:
        ran.append(str(ctx.actor.id))


class QueueVerifiedJob(Action):
    """Queue `verified_job` as the caller."""

    policy = "authenticated"

    async def handle(self, ctx: Context) -> str:
        job_id: str = await VerifiedJob.dispatch()
        return job_id
