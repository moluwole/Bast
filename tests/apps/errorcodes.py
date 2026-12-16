"""The error-codes test app (tests/test_error_codes.py): one action for each refusal Bast answers itself, each also an
MCP tool, so the `ERROR_CODES` setting can be seen renaming Bast's codes on every door.

- `who_am_i` (signed in, read-only) answers the caller;
- `owner_only` (mutating, audited) is refused by its policy for anyone but an organization owner;
- `note_get` takes a `Note` record: a missing id is refused by Bast's own record load;
- `note_create` takes a title of at least one character: an empty one is invalid input;
- `in_org` takes its organization from its `organization_id` argument (`organization_argument`);
- the GraphQL subscription `notes.added` is for owners only (`errorcodes.owner`).

It declares its model itself, so it is built with the `fresh_process` fixture.
"""

from typing import Annotated, Any

from pydantic import Field

from bast import Action, Context, Model, field, policy
from bast._context import Actor
from bast.subscriptions import subscription


subscription("notes.added", policy="errorcodes.owner")


class Note(Model):
    title: str = field(max_length=100)


@policy("errorcodes.owner")
def _owner(actor: Actor, record: Any | None) -> bool:
    return "owner" in actor.roles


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
