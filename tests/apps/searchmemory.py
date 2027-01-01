"""A small app for the `memory` search backend: a searchable tenant `Note` with a policy scope hiding private notes
from everyone but owners (and so no facets: an external backend refuses facets on a scoped model), and a job that
saves notes a chunk at a time.

It declares its models itself, so it is built with the `fresh_process` fixture.
"""

from bast import Context, Job, Model, policy
from bast._context import Actor
from bast.models.query import Query
from bast.policies import scope


class Note(Model):
    title: str
    body: str | None = None
    private: bool = False
    organization_id: int  # typing-only declaration of the generated tenant column

    class Meta:
        search = {"text": {"title": 2, "body": 1}}


@scope(Note)
def private_for_owners(actor: Actor, query: Query[Note]) -> Query[Note]:
    """Only owners see private notes."""
    if actor.has_role("owner"):
        return query
    return query.where(private=False)


@policy("notes.anyone")
def anyone(actor: Actor, record: object | None) -> bool:
    return True


class Controls:
    fail_at_row: int | None = None


controls = Controls()


class ImportNotes(Job):
    """Save a note titled "imported N" for each of rows 1..`count`, one row a chunk; fails (RuntimeError) on row
    `controls.fail_at_row`, once."""

    policy = "notes.anyone"
    retries = 0

    async def handle(self, ctx: Context, count: int = 3) -> None:
        async for batch in ctx.chunks(list(range(1, count + 1)), size=1):
            for row in batch:
                if row == controls.fail_at_row:
                    controls.fail_at_row = None
                    raise RuntimeError(f"row {row} could not be imported")
                await Note(title=f"imported {row}").save()
