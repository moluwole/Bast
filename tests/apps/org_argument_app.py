"""A small app for the organization-argument tests (tests/organizations/test_organization_argument.py): its
tenant actions take the organization from their `organization_id` input instead of the organization header.

- `TenantAction`, an abstract base declaring `organization_argument = "organization_id"`: how an app makes
  every tenant action take the argument without repeating it.
- `Note`, a tenant row; `add_note` (mutating, a tool) and `list_notes` (read-only, a tool) take the argument;
  `header_notes` (read-only, a tool) is a plain action that still reads the header.

It declares its model itself, so it is built with the `fresh_process` fixture.
"""

from typing import Any

from bast import Action, Context, Model, field


class Note(Model):
    text: str = field(max_length=80)


class TenantAction(Action, abstract=True):
    organization_argument = "organization_id"


class AddNote(TenantAction):
    """Add a note to the organization."""

    policy = "authenticated"
    tool = True

    async def handle(self, ctx: Context, organization_id: int, text: str) -> Note:
        note = Note(text=text)
        await note.save()
        return note


class ListNotes(TenantAction):
    """The organization's notes, with who is calling and where."""

    policy = "authenticated"
    mutates = False
    tool = True

    async def handle(self, ctx: Context, organization_id: int) -> dict[str, Any]:
        notes = await Note.where().order_by("id").get()
        return {
            "organization_id": ctx.organization_id,
            "roles": sorted(ctx.actor.roles),
            "notes": [note.text for note in notes],
        }


class HeaderNotes(Action):
    """The organization's notes, in the organization the header names."""

    policy = "authenticated"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> dict[str, Any]:
        notes = await Note.where().order_by("id").get()
        return {"organization_id": ctx.organization_id, "notes": [note.text for note in notes]}
